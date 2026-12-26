/*
 * CoreSplit frame pacing: a Vulkan layer that lets AI use the graphics card
 * only while a game has nothing to draw.
 *
 * The same library is loaded into both programs.
 *
 *   In the game it notes when a frame's first work is submitted and when the
 *   last of it is finished, and publishes that in a small shared file.
 *
 *   In the AI program it holds each piece of work back until the game's frame
 *   is done and the piece is expected to finish before the next one starts.
 *
 * Nothing the programs draw or compute is changed; work is only delayed.
 *
 *   CORESPLIT_PACE=1            loads the layer (see the manifest)
 *   CORESPLIT_PACE_ROLE=ai      this is the AI program; anything else is a game
 *   CORESPLIT_PACE_SHARE=5      percent of time the AI gets at the very least.
 *                               Only used when the gaps give it less than that,
 *                               so it slows down but never quite stops
 *   CORESPLIT_PACE_MARGIN=0.5   milliseconds kept clear before the next frame
 *   CORESPLIT_PACE_FILE=path    the shared file, for tests
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/futex.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/random.h>
#include <sys/stat.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>
#include <vulkan/vk_layer.h>
#include <vulkan/vulkan.h>

#define LAYER_NAME "VK_LAYER_CORESPLIT_pace"
#define EXPORT __attribute__((visibility("default")))
#define COUNT(a) (sizeof(a) / sizeof((a)[0]))

#define MS 1000000ull
#define SECOND 1000000000ull
#define GAME_STALE (250 * MS)   /* no frame for this long: loading, paused, gone */
#define SLOT_STALE (5 * SECOND) /* after this, another game may take the slot */
#define PERIODS 8
#define MAX_QUEUES 32
#define MAX_IN_FLIGHT 64
#define KNOWN 4096              /* command buffers whose duration is remembered */
#define RECENT 8
#define FIRST_GUESS (2 * MS)
#define MOST_SAVED (20.0 * (double)MS)  /* of the guaranteed share */
#define MOST_OWED (100.0 * (double)MS)

/* ---- the shared file; src/pacing.py reads the same layout --------------- */

#define PACE_VERSION 1
#define SLOTS 4
#define FRAME_RING 8192

typedef struct {
    _Atomic uint64_t owner;       /* random id of the program, 0 when free */
    _Atomic uint64_t last_present;
    _Atomic uint64_t frame_start;
    _Atomic uint64_t period;      /* shortest recent time between frame starts */
    _Atomic uint64_t busy_ns;     /* total time the card spent on frames */
    _Atomic uint64_t frames;
    _Atomic uint64_t idle_since;
    _Atomic uint32_t idle;        /* 1 between frames; also a futex */
    uint32_t pid;
    char name[16];
    _Atomic uint32_t frame_us[FRAME_RING]; /* time between presents */
} GameSlot;

typedef struct {
    _Atomic uint64_t owner;
    _Atomic uint64_t last_submit;
    _Atomic uint64_t pieces;      /* everything submitted, held back or not */
    _Atomic uint64_t paced;       /* those that had a game to wait for */
    _Atomic uint64_t gap_ns;      /* time used inside gaps */
    _Atomic uint64_t outside_ns;  /* time used from the guaranteed share */
    _Atomic uint64_t held_ns;     /* time spent waiting */
    _Atomic uint64_t overruns;    /* gap pieces still running at the next frame */
    _Atomic uint64_t overrun_ns;
    _Atomic uint64_t largest_ns;  /* slowly forgotten */
    uint32_t pid;
    uint32_t pad;
    char name[16];
} AiSlot;

typedef struct {
    _Atomic uint32_t off;         /* 1: pacing switched off by hand */
    uint32_t pad;
    AiSlot ai[SLOTS];
    GameSlot game[SLOTS];
} Shared;

/* ---- small helpers ------------------------------------------------------- */

static uint64_t now_ns(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (uint64_t)t.tv_sec * SECOND + (uint64_t)t.tv_nsec;
}

static void futex_wait(_Atomic uint32_t *word, uint32_t value, uint64_t ns)
{
    struct timespec t = {(time_t)(ns / SECOND), (long)(ns % SECOND)};
    syscall(SYS_futex, word, FUTEX_WAIT, value, &t, NULL, 0);
}

static void futex_wake(_Atomic uint32_t *word)
{
    syscall(SYS_futex, word, FUTEX_WAKE, INT32_MAX, NULL, NULL, 0);
}

static double env_number(const char *name, double fallback, double low, double high)
{
    const char *text = getenv(name);
    char *end;
    if (!text || !*text)
        return fallback;
    double value = strtod(text, &end);
    if (*end || !(value >= low && value <= high)) {
        fprintf(stderr, "coresplit-pace: %s=%s is not between %g and %g; using %g\n", name, text, low, high, fallback);
        return fallback;
    }
    return value;
}

static Shared *shared;
static uint64_t self_id;
static bool is_ai;
static double ai_share;
static uint64_t margin_ns;
static pthread_once_t once = PTHREAD_ONCE_INIT;

static void set_up(void)
{
    const char *role = getenv("CORESPLIT_PACE_ROLE");
    is_ai = role && !strcmp(role, "ai");
    ai_share = env_number("CORESPLIT_PACE_SHARE", 5, 0, 100) / 100;
    margin_ns = (uint64_t)(env_number("CORESPLIT_PACE_MARGIN", 0.5, 0, 100) * (double)MS);
    if (getrandom(&self_id, sizeof self_id, 0) != sizeof self_id || !self_id)
        self_id = now_ns() ^ ((uint64_t)getpid() << 40) ^ 1;

    /* /dev/shm rather than the runtime folder: Steam's container shares it. */
    char path[256];
    const char *given = getenv("CORESPLIT_PACE_FILE");
    if (given && *given)
        snprintf(path, sizeof path, "%s", given);
    else
        snprintf(path, sizeof path, "/dev/shm/coresplit-pace-%d-%u", PACE_VERSION, (unsigned)getuid());
    int fd = open(path, O_RDWR | O_CREAT | O_CLOEXEC | O_NOFOLLOW, 0600);
    struct stat info;
    if (fd < 0 || fstat(fd, &info) || !S_ISREG(info.st_mode) || info.st_uid != getuid() ||
        (info.st_size < (off_t)sizeof(Shared) && ftruncate(fd, sizeof(Shared)))) {
        fprintf(stderr, "coresplit-pace: cannot use %s; frames are not paced\n", path);
    } else {
        void *map = mmap(NULL, sizeof(Shared), PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
        shared = map == MAP_FAILED ? NULL : map;
    }
    if (fd >= 0)
        close(fd);
}

static void own_name(char out[16])
{
    memset(out, 0, 16);
    int fd = open("/proc/self/comm", O_RDONLY | O_CLOEXEC);
    if (fd < 0)
        return;
    ssize_t n = read(fd, out, 15);
    close(fd);
    if (n > 0 && out[n - 1] == '\n')
        out[n - 1] = 0;
}

/* ---- what the layer knows about each device ------------------------------ */

typedef struct Device Device;

typedef struct {
    VkQueue handle;
    bool works;             /* can draw or compute, not just copy */
    bool dirty;             /* the game used it since the last present */
    pthread_mutex_t lock;   /* the layer submits too, so every use is guarded */
} Queue;

typedef struct Job {
    struct Job *next;
    VkFence fences[MAX_QUEUES];
    uint32_t count;
    /* AI only */
    VkCommandBuffer command;
    uint64_t submitted, expected;
    bool in_gap;
} Job;

typedef struct {
    VkCommandBuffer command;
    uint64_t last, before; /* its last two durations; 0 if it has not run */
} Known;

struct Device {
    Device *next;
    void *key;
    VkDevice handle;
    PFN_vkGetDeviceProcAddr get;
    PFN_vkDestroyDevice DestroyDevice;
    PFN_vkGetDeviceQueue GetDeviceQueue;
    PFN_vkGetDeviceQueue2 GetDeviceQueue2;
    PFN_vkQueueSubmit QueueSubmit;
    PFN_vkQueueSubmit2 QueueSubmit2;
    PFN_vkQueueBindSparse QueueBindSparse;
    PFN_vkQueueWaitIdle QueueWaitIdle;
    PFN_vkDeviceWaitIdle DeviceWaitIdle;
    PFN_vkQueuePresentKHR QueuePresentKHR;
    PFN_vkBeginCommandBuffer BeginCommandBuffer;
    PFN_vkCreateFence CreateFence;
    PFN_vkDestroyFence DestroyFence;
    PFN_vkResetFences ResetFences;
    PFN_vkWaitForFences WaitForFences;

    uint32_t families;
    bool family_works[64];
    Queue queues[MAX_QUEUES];
    _Atomic uint32_t queue_count;

    /* the thread that waits for the card, and everything it shares */
    pthread_mutex_t lock;
    pthread_cond_t work;
    pthread_t waiter;
    bool waiting, stop;
    Job *first, *last;
    VkFence *spare;
    uint32_t spare_count, spare_room;

    /* game */
    bool in_frame;
    uint32_t unfinished;            /* presented frames still being drawn */
    uint64_t starts[PERIODS + 1];
    uint32_t start_count;

    /* AI */
    _Atomic uint32_t finished;      /* pieces finished; also a futex */
    uint32_t in_flight;
    uint64_t in_flight_ns;
    uint64_t last_end;
    uint64_t recent[RECENT];        /* durations of the latest pieces of any kind */
    uint32_t recent_next;
    double credit;
    uint64_t credit_at;
    Known known[KNOWN];
};

typedef struct Instance {
    struct Instance *next;
    void *key;
    VkInstance handle;
    PFN_vkGetInstanceProcAddr get;
    PFN_vkDestroyInstance DestroyInstance;
    PFN_vkGetPhysicalDeviceQueueFamilyProperties GetFamilies;
} Instance;

static pthread_rwlock_t tables = PTHREAD_RWLOCK_INITIALIZER;
static Instance *instances;
static Device *devices;

#define KEY(handle) (*(void **)(handle))

static Instance *instance_of(void *handle)
{
    pthread_rwlock_rdlock(&tables);
    Instance *found = instances;
    while (found && found->key != KEY(handle))
        found = found->next;
    pthread_rwlock_unlock(&tables);
    return found;
}

static Device *device_of(void *handle)
{
    pthread_rwlock_rdlock(&tables);
    Device *found = devices;
    while (found && found->key != KEY(handle))
        found = found->next;
    pthread_rwlock_unlock(&tables);
    return found;
}

static Queue *queue_of(Device *dev, VkQueue handle)
{
    uint32_t count = atomic_load(&dev->queue_count);
    for (uint32_t i = 0; i < count; i++)
        if (dev->queues[i].handle == handle)
            return &dev->queues[i];
    return NULL;
}

/* ---- fences and the waiting thread --------------------------------------- */

/* dev->lock held */
static VkFence take_fence(Device *dev)
{
    if (dev->spare_count)
        return dev->spare[--dev->spare_count];
    VkFenceCreateInfo info = {.sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
    VkFence fence;
    return dev->CreateFence(dev->handle, &info, NULL, &fence) == VK_SUCCESS ? fence : VK_NULL_HANDLE;
}

/* dev->lock held */
static void give_back(Device *dev, VkFence fence, bool signalled)
{
    if (dev->spare_count == dev->spare_room) {
        uint32_t room = dev->spare_room ? dev->spare_room * 2 : 32;
        VkFence *grown = realloc(dev->spare, room * sizeof *grown);
        if (!grown) {
            dev->DestroyFence(dev->handle, fence, NULL);
            return;
        }
        dev->spare = grown;
        dev->spare_room = room;
    }
    if (signalled && dev->ResetFences(dev->handle, 1, &fence) != VK_SUCCESS) {
        dev->DestroyFence(dev->handle, fence, NULL);
        return;
    }
    dev->spare[dev->spare_count++] = fence;
}

static void frame_finished(Device *dev);
static void piece_finished(Device *dev, const Job *job, uint64_t end);

static void *wait_for_card(void *arg)
{
    Device *dev = arg;
    pthread_setname_np(pthread_self(), "coresplit-pace");
    pthread_mutex_lock(&dev->lock);
    for (;;) {
        while (!dev->first && !dev->stop)
            pthread_cond_wait(&dev->work, &dev->lock);
        Job *job = dev->first;
        if (!job)
            break;
        pthread_mutex_unlock(&dev->lock);
        dev->WaitForFences(dev->handle, job->count, job->fences, VK_TRUE, UINT64_MAX);
        uint64_t end = now_ns();
        pthread_mutex_lock(&dev->lock);
        dev->first = job->next;
        if (!dev->first)
            dev->last = NULL;
        for (uint32_t i = 0; i < job->count; i++)
            give_back(dev, job->fences[i], true);
        if (is_ai)
            piece_finished(dev, job, end);
        else
            frame_finished(dev);
        free(job);
    }
    pthread_mutex_unlock(&dev->lock);
    return NULL;
}

/* dev->lock held */
static void add_job(Device *dev, Job *job)
{
    job->next = NULL;
    if (dev->last)
        dev->last->next = job;
    else
        dev->first = job;
    dev->last = job;
    pthread_cond_signal(&dev->work);
}

/* dev->lock held */
static bool waiter_ready(Device *dev)
{
    if (!dev->waiting)
        dev->waiting = pthread_create(&dev->waiter, NULL, wait_for_card, dev) == 0;
    return dev->waiting;
}

/* ---- the game ------------------------------------------------------------ */

static GameSlot *game_slot; /* one per program, whichever device presents */
static pthread_mutex_t game_lock = PTHREAD_MUTEX_INITIALIZER;

static GameSlot *claim_game(uint64_t now)
{
    pthread_mutex_lock(&game_lock);
    if (game_slot && atomic_load(&game_slot->owner) != self_id)
        game_slot = NULL; /* paused so long that another game took it */
    for (int i = 0; !game_slot && i < SLOTS; i++) {
        GameSlot *slot = &shared->game[i];
        uint64_t owner = atomic_load(&slot->owner);
        uint64_t seen = atomic_load(&slot->last_present);
        if (owner && seen <= now && now - seen < SLOT_STALE)
            continue;
        if (!atomic_compare_exchange_strong(&slot->owner, &owner, self_id))
            continue;
        atomic_store(&slot->last_present, 0);
        atomic_store(&slot->frame_start, 0);
        atomic_store(&slot->period, 0);
        atomic_store(&slot->busy_ns, 0);
        atomic_store(&slot->frames, 0);
        atomic_store(&slot->idle_since, 0);
        atomic_store(&slot->idle, 0);
        slot->pid = (uint32_t)getpid();
        own_name(slot->name);
        game_slot = slot;
    }
    GameSlot *slot = game_slot;
    pthread_mutex_unlock(&game_lock);
    return slot;
}

static GameSlot *current_game(void)
{
    pthread_mutex_lock(&game_lock);
    GameSlot *slot = game_slot;
    pthread_mutex_unlock(&game_lock);
    return slot;
}

/* The game is about to submit work. */
static void game_submits(Device *dev, Queue *queue)
{
    pthread_mutex_lock(&dev->lock);
    queue->dirty = true;
    if (!dev->in_frame) {
        dev->in_frame = true;
        uint64_t now = now_ns();
        memmove(dev->starts, dev->starts + 1, sizeof dev->starts - sizeof dev->starts[0]);
        dev->starts[PERIODS] = now;
        if (dev->start_count < PERIODS + 1)
            dev->start_count++;
        uint64_t shortest = 0;
        for (uint32_t i = PERIODS + 2 - dev->start_count; i <= PERIODS; i++) {
            uint64_t period = dev->starts[i] - dev->starts[i - 1];
            if (!shortest || period < shortest)
                shortest = period;
        }
        GameSlot *slot = current_game();
        if (slot) {
            atomic_store(&slot->period, shortest);
            atomic_store(&slot->frame_start, now);
            atomic_store(&slot->idle, 0);
        }
    }
    pthread_mutex_unlock(&dev->lock);
}

/* The game is about to show a frame: find out when the card is done with it. */
static void game_presents(Device *dev)
{
    uint64_t now = now_ns();
    GameSlot *slot = claim_game(now);
    if (!slot)
        return;
    uint64_t before = atomic_exchange(&slot->last_present, now);
    if (before && now > before) {
        uint64_t us = (now - before) / 1000;
        uint64_t n = atomic_load(&slot->frames);
        atomic_store(&slot->frame_us[n % FRAME_RING], us > UINT32_MAX ? UINT32_MAX : (uint32_t)us);
        atomic_store(&slot->frames, n + 1);
    }

    Job *job = calloc(1, sizeof *job);
    if (!job)
        return;
    pthread_mutex_lock(&dev->lock);
    bool ready = waiter_ready(dev);
    pthread_mutex_unlock(&dev->lock);
    uint32_t count = atomic_load(&dev->queue_count);
    for (uint32_t i = 0; ready && i < count; i++) {
        Queue *queue = &dev->queues[i];
        pthread_mutex_lock(&dev->lock);
        bool dirty = queue->dirty;
        queue->dirty = false;
        VkFence fence = dirty ? take_fence(dev) : VK_NULL_HANDLE;
        pthread_mutex_unlock(&dev->lock);
        if (!fence)
            continue;
        pthread_mutex_lock(&queue->lock);
        VkResult result = dev->QueueSubmit(queue->handle, 0, NULL, fence);
        pthread_mutex_unlock(&queue->lock);
        if (result == VK_SUCCESS) {
            job->fences[job->count++] = fence;
        } else {
            pthread_mutex_lock(&dev->lock);
            give_back(dev, fence, false);
            pthread_mutex_unlock(&dev->lock);
        }
    }
    pthread_mutex_lock(&dev->lock);
    dev->in_frame = false;
    if (job->count) {
        dev->unfinished++;
        add_job(dev, job);
    } else {
        free(job);
    }
    pthread_mutex_unlock(&dev->lock);
}

/* dev->lock held */
static void frame_finished(Device *dev)
{
    dev->unfinished--;
    GameSlot *slot = current_game();
    if (!slot || dev->in_frame || dev->unfinished)
        return; /* the next frame is already on its way */
    uint64_t start = atomic_load(&slot->frame_start), now = now_ns();
    if (start && now > start)
        atomic_fetch_add(&slot->busy_ns, now - start);
    atomic_store(&slot->idle_since, now);
    atomic_store(&slot->idle, 1);
    futex_wake(&slot->idle);
}

/* ---- the AI -------------------------------------------------------------- */

static AiSlot *_Atomic ai_slot;

static AiSlot *claim_ai(uint64_t now)
{
    /* called with the queue's lock held; a second queue at worst claims twice */
    AiSlot *held = ai_slot;
    if (held && atomic_load(&held->owner) == self_id)
        return held;
    for (int i = 0; i < SLOTS; i++) {
        AiSlot *slot = &shared->ai[i];
        uint64_t owner = atomic_load(&slot->owner);
        uint64_t seen = atomic_load(&slot->last_submit);
        /* An AI server can sit idle for long, so ask whether it still runs. */
        if (owner && seen <= now && now - seen < SLOT_STALE)
            continue;
        if (owner && !kill((pid_t)slot->pid, 0))
            continue;
        if (!atomic_compare_exchange_strong(&slot->owner, &owner, self_id))
            continue;
        _Atomic uint64_t *numbers[] = {&slot->pieces, &slot->paced, &slot->gap_ns, &slot->outside_ns,
                                       &slot->held_ns, &slot->overruns, &slot->overrun_ns, &slot->largest_ns};
        for (size_t n = 0; n < COUNT(numbers); n++)
            atomic_store(numbers[n], 0);
        slot->pid = (uint32_t)getpid();
        own_name(slot->name);
        atomic_store(&slot->last_submit, now);
        ai_slot = slot;
        return slot;
    }
    return NULL;
}

static Known *known_place(Device *dev, VkCommandBuffer command)
{
    uint64_t hash = ((uint64_t)(uintptr_t)command >> 4) * 0x9E3779B97F4A7C15ull;
    return &dev->known[hash >> 52]; /* 12 bits: KNOWN entries */
}

/*
 * Go by the slower of two times, unless it is far off. Now and then a piece
 * takes seconds: a shader being compiled, memory being moved. One of those must
 * not make everything after it look too long to fit.
 */
static uint64_t likely(uint64_t a, uint64_t b)
{
    uint64_t slow = a > b ? a : b, fast = a > b ? b : a;
    return slow > 8 * fast && slow > FIRST_GUESS ? fast : slow;
}

/* dev->lock held */
static uint64_t expected_ns(Device *dev, VkCommandBuffer command)
{
    Known *known = known_place(dev, command);
    if (known->command == command && known->before)
        return likely(known->last, known->before);
    uint64_t longest = 0, second = 0;
    for (int i = 0; i < RECENT; i++) {
        uint64_t ns = dev->recent[i];
        if (ns > longest) {
            second = longest;
            longest = ns;
        } else if (ns > second) {
            second = ns;
        }
    }
    return likely(longest, second);
}

typedef enum { FREE, GAP, SHARE } Verdict;

/* What the games allow right now. */
typedef struct {
    bool idle;          /* no game is drawing */
    uint64_t since;     /* and none has been since then */
    uint64_t deadline;  /* when the first of them starts its next frame */
    uint64_t period;
    GameSlot *watch;    /* the one to wait for before looking again */
} View;

static bool look_at_games(uint64_t now, View *view)
{
    bool any = false;
    *view = (View){.idle = true, .deadline = UINT64_MAX};
    for (int i = 0; i < SLOTS; i++) {
        GameSlot *slot = &shared->game[i];
        uint64_t seen = atomic_load(&slot->last_present);
        if (!atomic_load(&slot->owner) || !seen || (now > seen && now - seen > GAME_STALE))
            continue;
        any = true;
        uint64_t length = atomic_load(&slot->period);
        uint64_t next = atomic_load(&slot->frame_start) + length;
        if (length > view->period)
            view->period = length;
        if (!atomic_load(&slot->idle)) {
            view->idle = false;
            view->watch = slot;
        } else {
            uint64_t since = atomic_load(&slot->idle_since);
            if (since > view->since)
                view->since = since;
            if (view->idle && next < view->deadline)
                view->watch = slot;
        }
        if (next < view->deadline)
            view->deadline = next;
    }
    return any;
}

/* Wait until a piece of `command` may run. Returns with it counted as running. */
static Verdict hold_back(Device *dev, VkCommandBuffer command, uint64_t *expected)
{
    uint64_t arrived = now_ns(), now = arrived;
    Verdict verdict;
    for (;; now = now_ns()) {
        View view;
        if (atomic_load(&shared->off) || !look_at_games(now, &view)) {
            verdict = FREE;
            break;
        }
        pthread_mutex_lock(&dev->lock);
        uint32_t finished = atomic_load(&dev->finished);
        uint64_t need = expected_ns(dev, command);
        uint64_t queued = dev->in_flight_ns;
        bool room = dev->in_flight < MAX_IN_FLIGHT;

        /* The guaranteed share is saved up over time, up to a point.
         * Work done in gaps counts against it; see piece_finished. */
        double price = (double)need < MOST_SAVED ? (double)need : MOST_SAVED;
        dev->credit += dev->credit_at ? (double)(now - dev->credit_at) * ai_share : 0;
        dev->credit_at = now;
        if (dev->credit > MOST_SAVED)
            dev->credit = MOST_SAVED;

        bool fits = view.idle && room && now + queued + need + margin_ns <= view.deadline;
        /* This one will hold up a frame, so start it right as a gap opens,
         * unless none does. */
        bool best_moment = (view.idle && now - view.since < MS) || now - arrived > 4 * view.period;
        bool saved = room && !queued && ai_share > 0 && dev->credit >= price && best_moment;
        if (fits || saved) {
            verdict = fits ? GAP : SHARE;
            dev->in_flight++;
            dev->in_flight_ns += need;
            *expected = need;
            pthread_mutex_unlock(&dev->lock);
            break;
        }
        pthread_mutex_unlock(&dev->lock);
        if (view.idle && queued)
            futex_wait(&dev->finished, finished, MS / 2);
        else
            futex_wait(&view.watch->idle, view.idle ? 1 : 0, 2 * MS);
    }
    AiSlot *slot = ai_slot;
    if (slot && now > arrived)
        atomic_fetch_add(&slot->held_ns, now - arrived);
    return verdict;
}

/* dev->lock held */
static void piece_finished(Device *dev, const Job *job, uint64_t end)
{
    uint64_t start = job->submitted > dev->last_end ? job->submitted : dev->last_end;
    uint64_t took = end > start ? end - start : 0;
    dev->last_end = end;
    dev->in_flight--;
    dev->in_flight_ns -= job->expected;

    Known *known = known_place(dev, job->command);
    if (known->command != job->command)
        *known = (Known){.command = job->command};
    known->before = known->last;
    known->last = took ? took : 1;
    dev->recent[dev->recent_next++ % RECENT] = took;
    /* Gaps use up the share, but only the share itself can go into debt. */
    double floor = !job->in_gap ? -MOST_OWED : dev->credit < 0 ? dev->credit : 0;
    dev->credit -= (double)took;
    if (dev->credit < floor)
        dev->credit = floor;

    AiSlot *slot = ai_slot;
    if (slot) {
        atomic_fetch_add(job->in_gap ? &slot->gap_ns : &slot->outside_ns, took);
        uint64_t largest = atomic_load(&slot->largest_ns);
        atomic_store(&slot->largest_ns, took > largest ? took : (largest * 255 + took) / 256);
        uint64_t over = 0;
        for (int i = 0; job->in_gap && i < SLOTS; i++) {
            uint64_t next = atomic_load(&shared->game[i].frame_start);
            if (atomic_load(&shared->game[i].owner) && next > start && next < end && end - next > over)
                over = end - next;
        }
        if (over) {
            atomic_fetch_add(&slot->overruns, 1);
            atomic_fetch_add(&slot->overrun_ns, over);
        }
    }
    atomic_fetch_add(&dev->finished, 1);
    futex_wake(&dev->finished);
}

/* One way to send a piece, whichever version of vkQueueSubmit it came from. */
typedef struct {
    const VkSubmitInfo *one;
    const VkSubmitInfo2 *two;
} Piece;

static VkResult send(Device *dev, Queue *queue, Piece piece, VkFence fence)
{
    if (piece.two)
        return dev->QueueSubmit2(queue->handle, 1, piece.two, fence);
    return dev->QueueSubmit(queue->handle, 1, piece.one, fence);
}

/* queue->lock held */
static VkResult send_paced(Device *dev, Queue *queue, Piece piece, VkCommandBuffer command, VkFence fence)
{
    AiSlot *slot = claim_ai(now_ns());
    if (slot) {
        atomic_fetch_add(&slot->pieces, 1);
        atomic_store(&slot->last_submit, now_ns());
    }
    uint64_t expected = 0;
    Verdict verdict = command ? hold_back(dev, command, &expected) : FREE;
    if (verdict == FREE)
        return send(dev, queue, piece, fence);
    if (slot)
        atomic_fetch_add(&slot->paced, 1);

    Job *job = calloc(1, sizeof *job);
    pthread_mutex_lock(&dev->lock);
    VkFence own = job && waiter_ready(dev) ? take_fence(dev) : VK_NULL_HANDLE;
    pthread_mutex_unlock(&dev->lock);

    uint64_t submitted = now_ns();
    VkResult result = send(dev, queue, piece, own && !fence ? own : fence);
    VkResult watched = result;
    if (result == VK_SUCCESS && own && fence)
        watched = dev->QueueSubmit(queue->handle, 0, NULL, own);

    pthread_mutex_lock(&dev->lock);
    if (own && watched == VK_SUCCESS) {
        *job = (Job){.fences = {own}, .count = 1, .command = command, .submitted = submitted,
                     .expected = expected, .in_gap = verdict == GAP};
        add_job(dev, job);
    } else {
        if (own)
            give_back(dev, own, false);
        free(job);
        dev->in_flight--;
        dev->in_flight_ns -= expected;
    }
    pthread_mutex_unlock(&dev->lock);
    return result;
}

/*
 * A submission may carry many command buffers. They run in order either way,
 * so each goes on its own: waits stay with the first, signals with the last.
 */
static VkResult ai_submit(Device *dev, Queue *queue, uint32_t count, const VkSubmitInfo *infos, VkFence fence)
{
    for (uint32_t i = 0; i < count; i++) {
        const VkSubmitInfo *info = &infos[i];
        const VkTimelineSemaphoreSubmitInfo *values = info->pNext;
        bool plain = !values || (values->sType == VK_STRUCTURE_TYPE_TIMELINE_SEMAPHORE_SUBMIT_INFO && !values->pNext);
        uint32_t parts = plain && info->commandBufferCount > 1 ? info->commandBufferCount : 1;
        for (uint32_t p = 0; p < parts; p++) {
            bool first = p == 0, last = p == parts - 1;
            VkSubmitInfo part = *info;
            VkTimelineSemaphoreSubmitInfo part_values;
            if (parts > 1) {
                part.commandBufferCount = 1;
                part.pCommandBuffers = &info->pCommandBuffers[p];
                if (!first)
                    part.waitSemaphoreCount = 0;
                if (!last)
                    part.signalSemaphoreCount = 0;
                if (values) {
                    part_values = *values;
                    if (!first)
                        part_values.waitSemaphoreValueCount = 0;
                    if (!last)
                        part_values.signalSemaphoreValueCount = 0;
                    part.pNext = &part_values;
                }
            }
            VkCommandBuffer command = info->commandBufferCount ? info->pCommandBuffers[p] : VK_NULL_HANDLE;
            VkResult result = send_paced(dev, queue, (Piece){.one = &part}, command,
                                         last && i == count - 1 ? fence : VK_NULL_HANDLE);
            if (result != VK_SUCCESS)
                return result;
        }
    }
    return VK_SUCCESS;
}

static VkResult ai_submit2(Device *dev, Queue *queue, uint32_t count, const VkSubmitInfo2 *infos, VkFence fence)
{
    for (uint32_t i = 0; i < count; i++) {
        const VkSubmitInfo2 *info = &infos[i];
        uint32_t parts = !info->pNext && info->commandBufferInfoCount > 1 ? info->commandBufferInfoCount : 1;
        for (uint32_t p = 0; p < parts; p++) {
            bool last = p == parts - 1;
            VkSubmitInfo2 part = *info;
            if (parts > 1) {
                part.commandBufferInfoCount = 1;
                part.pCommandBufferInfos = &info->pCommandBufferInfos[p];
                if (p)
                    part.waitSemaphoreInfoCount = 0;
                if (!last)
                    part.signalSemaphoreInfoCount = 0;
            }
            VkCommandBuffer command =
                info->commandBufferInfoCount ? info->pCommandBufferInfos[p].commandBuffer : VK_NULL_HANDLE;
            VkResult result = send_paced(dev, queue, (Piece){.two = &part}, command,
                                         last && i == count - 1 ? fence : VK_NULL_HANDLE);
            if (result != VK_SUCCESS)
                return result;
        }
    }
    return VK_SUCCESS;
}

/* ---- the functions the layer replaces ------------------------------------ */

static VKAPI_ATTR VkResult VKAPI_CALL pace_QueueSubmit(VkQueue handle, uint32_t count, const VkSubmitInfo *infos,
                                                       VkFence fence)
{
    Device *dev = device_of(handle);
    Queue *queue = queue_of(dev, handle);
    if (!queue)
        return dev->QueueSubmit(handle, count, infos, fence);
    if (!is_ai && count && queue->works)
        game_submits(dev, queue);
    pthread_mutex_lock(&queue->lock);
    VkResult result = is_ai && count && queue->works ? ai_submit(dev, queue, count, infos, fence)
                                                     : dev->QueueSubmit(handle, count, infos, fence);
    pthread_mutex_unlock(&queue->lock);
    return result;
}

static VKAPI_ATTR VkResult VKAPI_CALL pace_QueueSubmit2(VkQueue handle, uint32_t count, const VkSubmitInfo2 *infos,
                                                        VkFence fence)
{
    Device *dev = device_of(handle);
    Queue *queue = queue_of(dev, handle);
    if (!queue)
        return dev->QueueSubmit2(handle, count, infos, fence);
    if (!is_ai && count && queue->works)
        game_submits(dev, queue);
    pthread_mutex_lock(&queue->lock);
    VkResult result = is_ai && count && queue->works ? ai_submit2(dev, queue, count, infos, fence)
                                                     : dev->QueueSubmit2(handle, count, infos, fence);
    pthread_mutex_unlock(&queue->lock);
    return result;
}

static VKAPI_ATTR VkResult VKAPI_CALL pace_QueueBindSparse(VkQueue handle, uint32_t count,
                                                           const VkBindSparseInfo *infos, VkFence fence)
{
    Device *dev = device_of(handle);
    Queue *queue = queue_of(dev, handle);
    if (queue)
        pthread_mutex_lock(&queue->lock);
    VkResult result = dev->QueueBindSparse(handle, count, infos, fence);
    if (queue)
        pthread_mutex_unlock(&queue->lock);
    return result;
}

static VKAPI_ATTR VkResult VKAPI_CALL pace_QueueWaitIdle(VkQueue handle)
{
    Device *dev = device_of(handle);
    Queue *queue = queue_of(dev, handle);
    if (queue)
        pthread_mutex_lock(&queue->lock);
    VkResult result = dev->QueueWaitIdle(handle);
    if (queue)
        pthread_mutex_unlock(&queue->lock);
    return result;
}

static VKAPI_ATTR VkResult VKAPI_CALL pace_DeviceWaitIdle(VkDevice handle)
{
    Device *dev = device_of(handle);
    uint32_t count = atomic_load(&dev->queue_count);
    for (uint32_t i = 0; i < count; i++)
        pthread_mutex_lock(&dev->queues[i].lock);
    VkResult result = dev->DeviceWaitIdle(handle);
    for (uint32_t i = count; i-- > 0;)
        pthread_mutex_unlock(&dev->queues[i].lock);
    return result;
}

static VKAPI_ATTR VkResult VKAPI_CALL pace_QueuePresentKHR(VkQueue handle, const VkPresentInfoKHR *info)
{
    Device *dev = device_of(handle);
    Queue *queue = queue_of(dev, handle);
    if (!is_ai)
        game_presents(dev);
    if (queue)
        pthread_mutex_lock(&queue->lock);
    VkResult result = dev->QueuePresentKHR(handle, info);
    if (queue)
        pthread_mutex_unlock(&queue->lock);
    return result;
}

/* Recording anew means the old duration says nothing about this one. */
static VKAPI_ATTR VkResult VKAPI_CALL pace_BeginCommandBuffer(VkCommandBuffer command,
                                                              const VkCommandBufferBeginInfo *info)
{
    Device *dev = device_of(command);
    pthread_mutex_lock(&dev->lock);
    Known *known = known_place(dev, command);
    if (known->command == command)
        *known = (Known){0};
    pthread_mutex_unlock(&dev->lock);
    return dev->BeginCommandBuffer(command, info);
}

static void remember_queue(Device *dev, VkQueue handle, uint32_t family)
{
    if (!handle)
        return;
    pthread_mutex_lock(&dev->lock);
    uint32_t count = atomic_load(&dev->queue_count);
    if (!queue_of(dev, handle) && count < MAX_QUEUES) {
        Queue *queue = &dev->queues[count];
        queue->handle = handle;
        queue->works = family < COUNT(dev->family_works) && dev->family_works[family];
        pthread_mutex_init(&queue->lock, NULL);
        atomic_store(&dev->queue_count, count + 1);
    }
    pthread_mutex_unlock(&dev->lock);
}

static VKAPI_ATTR void VKAPI_CALL pace_GetDeviceQueue(VkDevice handle, uint32_t family, uint32_t index, VkQueue *queue)
{
    Device *dev = device_of(handle);
    dev->GetDeviceQueue(handle, family, index, queue);
    remember_queue(dev, *queue, family);
}

static VKAPI_ATTR void VKAPI_CALL pace_GetDeviceQueue2(VkDevice handle, const VkDeviceQueueInfo2 *info, VkQueue *queue)
{
    Device *dev = device_of(handle);
    dev->GetDeviceQueue2(handle, info, queue);
    remember_queue(dev, *queue, info->queueFamilyIndex);
}

static VKAPI_ATTR VkResult VKAPI_CALL pace_CreateInstance(const VkInstanceCreateInfo *info,
                                                          const VkAllocationCallbacks *allocator, VkInstance *out)
{
    pthread_once(&once, set_up);
    VkLayerInstanceCreateInfo *chain = (void *)info->pNext;
    while (chain && !(chain->sType == VK_STRUCTURE_TYPE_LOADER_INSTANCE_CREATE_INFO &&
                      chain->function == VK_LAYER_LINK_INFO))
        chain = (void *)chain->pNext;
    if (!chain)
        return VK_ERROR_INITIALIZATION_FAILED;
    PFN_vkGetInstanceProcAddr get = chain->u.pLayerInfo->pfnNextGetInstanceProcAddr;
    chain->u.pLayerInfo = chain->u.pLayerInfo->pNext;
    PFN_vkCreateInstance create = (PFN_vkCreateInstance)get(NULL, "vkCreateInstance");
    Instance *made = calloc(1, sizeof *made);
    if (!create || !made) {
        free(made);
        return VK_ERROR_INITIALIZATION_FAILED;
    }
    VkResult result = create(info, allocator, out);
    if (result != VK_SUCCESS) {
        free(made);
        return result;
    }
    made->key = KEY(*out);
    made->handle = *out;
    made->get = get;
    made->DestroyInstance = (PFN_vkDestroyInstance)get(*out, "vkDestroyInstance");
    made->GetFamilies =
        (PFN_vkGetPhysicalDeviceQueueFamilyProperties)get(*out, "vkGetPhysicalDeviceQueueFamilyProperties");
    pthread_rwlock_wrlock(&tables);
    made->next = instances;
    instances = made;
    pthread_rwlock_unlock(&tables);
    return VK_SUCCESS;
}

static VKAPI_ATTR void VKAPI_CALL pace_DestroyInstance(VkInstance handle, const VkAllocationCallbacks *allocator)
{
    if (!handle)
        return;
    pthread_rwlock_wrlock(&tables);
    Instance **link = &instances;
    while (*link && (*link)->key != KEY(handle))
        link = &(*link)->next;
    Instance *gone = *link;
    if (gone)
        *link = gone->next;
    pthread_rwlock_unlock(&tables);
    if (gone)
        gone->DestroyInstance(handle, allocator);
    free(gone);
}

static VKAPI_ATTR VkResult VKAPI_CALL pace_CreateDevice(VkPhysicalDevice physical, const VkDeviceCreateInfo *info,
                                                        const VkAllocationCallbacks *allocator, VkDevice *out)
{
    Instance *instance = instance_of(physical);
    VkLayerDeviceCreateInfo *chain = (void *)info->pNext;
    while (chain && !(chain->sType == VK_STRUCTURE_TYPE_LOADER_DEVICE_CREATE_INFO &&
                      chain->function == VK_LAYER_LINK_INFO))
        chain = (void *)chain->pNext;
    if (!chain || !instance)
        return VK_ERROR_INITIALIZATION_FAILED;
    PFN_vkGetInstanceProcAddr get_instance = chain->u.pLayerInfo->pfnNextGetInstanceProcAddr;
    PFN_vkGetDeviceProcAddr get = chain->u.pLayerInfo->pfnNextGetDeviceProcAddr;
    chain->u.pLayerInfo = chain->u.pLayerInfo->pNext;
    PFN_vkCreateDevice create = (PFN_vkCreateDevice)get_instance(instance->handle, "vkCreateDevice");
    Device *dev = calloc(1, sizeof *dev);
    if (!create || !dev) {
        free(dev);
        return VK_ERROR_INITIALIZATION_FAILED;
    }
    VkResult result = create(physical, info, allocator, out);
    if (result != VK_SUCCESS) {
        free(dev);
        return result;
    }
    dev->key = KEY(*out);
    dev->handle = *out;
    dev->get = get;
    for (int i = 0; i < RECENT; i++)
        dev->recent[i] = FIRST_GUESS;
    pthread_mutex_init(&dev->lock, NULL);
    pthread_cond_init(&dev->work, NULL);
#define LOAD(name) dev->name = (PFN_vk##name)get(*out, "vk" #name)
    LOAD(DestroyDevice);
    LOAD(GetDeviceQueue);
    LOAD(GetDeviceQueue2);
    LOAD(QueueSubmit);
    LOAD(QueueSubmit2);
    LOAD(QueueBindSparse);
    LOAD(QueueWaitIdle);
    LOAD(DeviceWaitIdle);
    LOAD(QueuePresentKHR);
    LOAD(BeginCommandBuffer);
    LOAD(CreateFence);
    LOAD(DestroyFence);
    LOAD(ResetFences);
    LOAD(WaitForFences);
#undef LOAD
    if (!dev->QueueSubmit2)
        dev->QueueSubmit2 = (PFN_vkQueueSubmit2)get(*out, "vkQueueSubmit2KHR");

    VkQueueFamilyProperties families[COUNT(dev->family_works)];
    uint32_t count = COUNT(families);
    instance->GetFamilies(physical, &count, families);
    for (uint32_t i = 0; i < count; i++)
        dev->family_works[i] = families[i].queueFlags & (VK_QUEUE_GRAPHICS_BIT | VK_QUEUE_COMPUTE_BIT);

    pthread_rwlock_wrlock(&tables);
    dev->next = devices;
    devices = dev;
    pthread_rwlock_unlock(&tables);
    return VK_SUCCESS;
}

static VKAPI_ATTR void VKAPI_CALL pace_DestroyDevice(VkDevice handle, const VkAllocationCallbacks *allocator)
{
    if (!handle)
        return;
    pthread_rwlock_wrlock(&tables);
    Device **link = &devices;
    while (*link && (*link)->key != KEY(handle))
        link = &(*link)->next;
    Device *dev = *link;
    if (dev)
        *link = dev->next;
    pthread_rwlock_unlock(&tables);
    if (!dev)
        return;
    pthread_mutex_lock(&dev->lock);
    dev->stop = true;
    bool waiting = dev->waiting;
    pthread_cond_signal(&dev->work);
    pthread_mutex_unlock(&dev->lock);
    if (waiting)
        pthread_join(dev->waiter, NULL);
    for (uint32_t i = 0; i < dev->spare_count; i++)
        dev->DestroyFence(handle, dev->spare[i], NULL);
    free(dev->spare);
    dev->DestroyDevice(handle, allocator);
    free(dev);
}

/* ---- what the loader asks for -------------------------------------------- */

static VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL pace_GetInstanceProcAddr(VkInstance handle, const char *name);
static VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL pace_GetDeviceProcAddr(VkDevice handle, const char *name);

#define OURS(function) {"vk" #function, (PFN_vkVoidFunction)pace_##function}
typedef struct {
    const char *name;
    PFN_vkVoidFunction function;
} Entry;

static const Entry instance_functions[] = {
    OURS(GetInstanceProcAddr), OURS(CreateInstance), OURS(DestroyInstance), OURS(CreateDevice),
};
static const Entry device_functions[] = {
    OURS(GetDeviceProcAddr), OURS(DestroyDevice),    OURS(GetDeviceQueue),     OURS(GetDeviceQueue2),
    OURS(QueueSubmit),       OURS(QueueSubmit2),     OURS(QueueBindSparse),    OURS(QueueWaitIdle),
    OURS(DeviceWaitIdle),    OURS(QueuePresentKHR),  OURS(BeginCommandBuffer),
    {"vkQueueSubmit2KHR", (PFN_vkVoidFunction)pace_QueueSubmit2},
};

static PFN_vkVoidFunction find(const Entry *entries, size_t count, const char *name)
{
    for (size_t i = 0; i < count; i++)
        if (!strcmp(entries[i].name, name))
            return entries[i].function;
    return NULL;
}

static VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL pace_GetDeviceProcAddr(VkDevice handle, const char *name)
{
    Device *dev = device_of(handle);
    PFN_vkVoidFunction next = dev->get(handle, name);
    PFN_vkVoidFunction own = shared ? find(device_functions, COUNT(device_functions), name) : NULL;
    if (!strcmp(name, "vkDestroyDevice"))
        own = (PFN_vkVoidFunction)pace_DestroyDevice;
    /* Never offer what the driver does not have. */
    return next && own ? own : next;
}

static VKAPI_ATTR PFN_vkVoidFunction VKAPI_CALL pace_GetInstanceProcAddr(VkInstance handle, const char *name)
{
    PFN_vkVoidFunction own = find(instance_functions, COUNT(instance_functions), name);
    if (own)
        return own;
    if (!handle)
        return NULL;
    Instance *instance = instance_of(handle);
    PFN_vkVoidFunction next = instance->get(handle, name);
    own = shared || !strcmp(name, "vkDestroyDevice") || !strcmp(name, "vkGetDeviceProcAddr")
              ? find(device_functions, COUNT(device_functions), name)
              : NULL;
    return next && own ? own : next;
}

EXPORT VKAPI_ATTR VkResult VKAPI_CALL vkNegotiateLoaderLayerInterfaceVersion(VkNegotiateLayerInterface *version)
{
    if (version->loaderLayerInterfaceVersion < 2)
        return VK_ERROR_INITIALIZATION_FAILED;
    version->loaderLayerInterfaceVersion = 2;
    version->pfnGetInstanceProcAddr = pace_GetInstanceProcAddr;
    version->pfnGetDeviceProcAddr = pace_GetDeviceProcAddr;
    version->pfnGetPhysicalDeviceProcAddr = NULL;
    return VK_SUCCESS;
}
