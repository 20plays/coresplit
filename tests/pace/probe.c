/*
 * A stand-in game and a stand-in AI, for testing the pacing layer.
 *
 *   probe game SECONDS FPS WORK_MS       draws at a steady rate, and says how
 *                                        long the card took per frame
 *   probe ai   SECONDS PIECES WORK_MS    sends PIECES command buffers per
 *                                        submission and says how many it got done
 *
 * With PROBE_STALL_MS set, the AI's first piece takes that long instead.
 *
 * The first thing either does is find out how much work takes WORK_MS here.
 */
#define _GNU_SOURCE
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <vulkan/vulkan.h>

static const uint32_t shader[] = {
#include "probe.spv.h"
};

#define CHECK(call) do { VkResult r_ = (call); if (r_ < 0) { \
    fprintf(stderr, "probe: %s: %d\n", #call, r_); exit(1); } } while (0)
#define GROUPS 1024
#define MAX_PIECES 256

static VkPhysicalDevice physical;
static VkDevice device;
static VkQueue queue;
static VkCommandPool pool;
static VkPipeline pipeline;
static VkPipelineLayout layout;
static VkDescriptorSet set;

static double ms(void)
{
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return (double)t.tv_sec * 1e3 + (double)t.tv_nsec / 1e6;
}

static void sleep_until(double when)
{
    struct timespec t = {(time_t)(when / 1e3), 0};
    t.tv_nsec = (long)((when - (double)t.tv_sec * 1e3) * 1e6);
    clock_nanosleep(CLOCK_MONOTONIC, TIMER_ABSTIME, &t, NULL);
}

static VkInstance start(int game)
{
    const char *instance_extensions[] = {"VK_KHR_surface", "VK_EXT_headless_surface"};
    const char *device_extensions[] = {"VK_KHR_swapchain"};
    VkApplicationInfo app = {.sType = VK_STRUCTURE_TYPE_APPLICATION_INFO, .apiVersion = VK_API_VERSION_1_3};
    VkInstanceCreateInfo info = {.sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO, .pApplicationInfo = &app,
                                 .enabledExtensionCount = game ? 2 : 0, .ppEnabledExtensionNames = instance_extensions};
    VkInstance instance;
    CHECK(vkCreateInstance(&info, NULL, &instance));
    uint32_t one = 1;
    CHECK(vkEnumeratePhysicalDevices(instance, &one, &physical));
    if (!one)
        exit(1);
    float priority = 1;
    VkDeviceQueueCreateInfo queues = {.sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO, .queueCount = 1,
                                      .pQueuePriorities = &priority};
    VkPhysicalDeviceVulkan13Features v13 = {.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_3_FEATURES,
                                            .synchronization2 = VK_TRUE};
    VkPhysicalDeviceVulkan12Features v12 = {.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_VULKAN_1_2_FEATURES,
                                            .pNext = &v13, .timelineSemaphore = VK_TRUE};
    VkDeviceCreateInfo make = {.sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO, .pNext = &v12,
                               .queueCreateInfoCount = 1, .pQueueCreateInfos = &queues,
                               .enabledExtensionCount = game ? 1 : 0, .ppEnabledExtensionNames = device_extensions};
    CHECK(vkCreateDevice(physical, &make, NULL, &device));
    vkGetDeviceQueue(device, 0, 0, &queue);
    return instance;
}

static void prepare(void)
{
    VkBufferCreateInfo buffer_info = {.sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO, .size = GROUPS * 64 * 4,
                                      .usage = VK_BUFFER_USAGE_STORAGE_BUFFER_BIT};
    VkBuffer buffer;
    CHECK(vkCreateBuffer(device, &buffer_info, NULL, &buffer));
    VkMemoryRequirements needs;
    vkGetBufferMemoryRequirements(device, buffer, &needs);
    uint32_t type = 0;
    while (!(needs.memoryTypeBits >> type & 1))
        type++;
    VkMemoryAllocateInfo allocate = {.sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO, .allocationSize = needs.size,
                                     .memoryTypeIndex = type};
    VkDeviceMemory memory;
    CHECK(vkAllocateMemory(device, &allocate, NULL, &memory));
    CHECK(vkBindBufferMemory(device, buffer, memory, 0));

    VkDescriptorSetLayoutBinding binding = {.descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, .descriptorCount = 1,
                                            .stageFlags = VK_SHADER_STAGE_COMPUTE_BIT};
    VkDescriptorSetLayoutCreateInfo set_info = {.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_LAYOUT_CREATE_INFO,
                                                .bindingCount = 1, .pBindings = &binding};
    VkDescriptorSetLayout set_layout;
    CHECK(vkCreateDescriptorSetLayout(device, &set_info, NULL, &set_layout));
    VkPushConstantRange push = {VK_SHADER_STAGE_COMPUTE_BIT, 0, 4};
    VkPipelineLayoutCreateInfo layout_info = {.sType = VK_STRUCTURE_TYPE_PIPELINE_LAYOUT_CREATE_INFO,
                                              .setLayoutCount = 1, .pSetLayouts = &set_layout,
                                              .pushConstantRangeCount = 1, .pPushConstantRanges = &push};
    CHECK(vkCreatePipelineLayout(device, &layout_info, NULL, &layout));
    VkShaderModuleCreateInfo module_info = {.sType = VK_STRUCTURE_TYPE_SHADER_MODULE_CREATE_INFO,
                                            .codeSize = sizeof shader, .pCode = shader};
    VkShaderModule module;
    CHECK(vkCreateShaderModule(device, &module_info, NULL, &module));
    VkComputePipelineCreateInfo pipeline_info = {
        .sType = VK_STRUCTURE_TYPE_COMPUTE_PIPELINE_CREATE_INFO,
        .stage = {.sType = VK_STRUCTURE_TYPE_PIPELINE_SHADER_STAGE_CREATE_INFO, .stage = VK_SHADER_STAGE_COMPUTE_BIT,
                  .module = module, .pName = "main"},
        .layout = layout};
    CHECK(vkCreateComputePipelines(device, VK_NULL_HANDLE, 1, &pipeline_info, NULL, &pipeline));

    VkDescriptorPoolSize size = {VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, 1};
    VkDescriptorPoolCreateInfo pool_info = {.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_POOL_CREATE_INFO, .maxSets = 1,
                                            .poolSizeCount = 1, .pPoolSizes = &size};
    VkDescriptorPool sets;
    CHECK(vkCreateDescriptorPool(device, &pool_info, NULL, &sets));
    VkDescriptorSetAllocateInfo set_allocate = {.sType = VK_STRUCTURE_TYPE_DESCRIPTOR_SET_ALLOCATE_INFO,
                                                .descriptorPool = sets, .descriptorSetCount = 1,
                                                .pSetLayouts = &set_layout};
    CHECK(vkAllocateDescriptorSets(device, &set_allocate, &set));
    VkDescriptorBufferInfo range = {buffer, 0, VK_WHOLE_SIZE};
    VkWriteDescriptorSet write = {.sType = VK_STRUCTURE_TYPE_WRITE_DESCRIPTOR_SET, .dstSet = set, .descriptorCount = 1,
                                  .descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, .pBufferInfo = &range};
    vkUpdateDescriptorSets(device, 1, &write, 0, NULL);
    VkCommandPoolCreateInfo commands = {.sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO,
                                        .flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT};
    CHECK(vkCreateCommandPool(device, &commands, NULL, &pool));
}

static void allocate(VkCommandBuffer *out, uint32_t count)
{
    VkCommandBufferAllocateInfo info = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO, .commandPool = pool,
                                        .commandBufferCount = count};
    CHECK(vkAllocateCommandBuffers(device, &info, out));
}

static void record(VkCommandBuffer command, uint32_t rounds, VkImage show)
{
    VkCommandBufferBeginInfo begin = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
    CHECK(vkBeginCommandBuffer(command, &begin));
    VkMemoryBarrier barrier = {.sType = VK_STRUCTURE_TYPE_MEMORY_BARRIER, .srcAccessMask = VK_ACCESS_SHADER_WRITE_BIT,
                               .dstAccessMask = VK_ACCESS_SHADER_READ_BIT | VK_ACCESS_SHADER_WRITE_BIT};
    vkCmdPipelineBarrier(command, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT, 0, 1,
                         &barrier, 0, NULL, 0, NULL);
    vkCmdBindPipeline(command, VK_PIPELINE_BIND_POINT_COMPUTE, pipeline);
    vkCmdBindDescriptorSets(command, VK_PIPELINE_BIND_POINT_COMPUTE, layout, 0, 1, &set, 0, NULL);
    vkCmdPushConstants(command, layout, VK_SHADER_STAGE_COMPUTE_BIT, 0, 4, &rounds);
    vkCmdDispatch(command, GROUPS, 1, 1);
    if (show) {
        VkImageMemoryBarrier present = {.sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER,
                                        .newLayout = VK_IMAGE_LAYOUT_PRESENT_SRC_KHR, .image = show,
                                        .subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1}};
        vkCmdPipelineBarrier(command, VK_PIPELINE_STAGE_ALL_COMMANDS_BIT, VK_PIPELINE_STAGE_ALL_COMMANDS_BIT, 0, 0,
                             NULL, 0, NULL, 1, &present);
    }
    CHECK(vkEndCommandBuffer(command));
}

static VkFence new_fence(VkFenceCreateFlags flags)
{
    VkFenceCreateInfo info = {.sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO, .flags = flags};
    VkFence fence;
    CHECK(vkCreateFence(device, &info, NULL, &fence));
    return fence;
}

/* Rounds that take about `want` milliseconds on an otherwise idle card. */
static uint32_t rounds_for(double want)
{
    const char *fixed = getenv("PROBE_ROUNDS_PER_MS");
    if (fixed)
        return (uint32_t)(atof(fixed) * want) + 1;
    VkCommandBuffer command;
    allocate(&command, 1);
    VkFence fence = new_fence(0);
    VkSubmitInfo submit = {.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO, .commandBufferCount = 1,
                           .pCommandBuffers = &command};
    uint32_t rounds = 1000;
    double best = 1e9;
    for (int i = 0; i < 12; i++) {
        record(command, rounds, VK_NULL_HANDLE);
        double from = ms();
        CHECK(vkQueueSubmit(queue, 1, &submit, fence));
        CHECK(vkWaitForFences(device, 1, &fence, VK_TRUE, UINT64_MAX));
        double took = ms() - from;
        CHECK(vkResetFences(device, 1, &fence));
        if (i > 1 && took / rounds < best)
            best = took / rounds;
        if (took < 5)
            rounds *= 2;
    }
    vkDestroyFence(device, fence, NULL);
    return (uint32_t)(want / best) + 1;
}

static int ascending(const void *a, const void *b)
{
    double x = *(const double *)a, y = *(const double *)b;
    return (x > y) - (x < y);
}

static void game(double seconds, double fps, double work)
{
    VkInstance instance = start(1);
    prepare();
    PFN_vkCreateHeadlessSurfaceEXT create =
        (PFN_vkCreateHeadlessSurfaceEXT)vkGetInstanceProcAddr(instance, "vkCreateHeadlessSurfaceEXT");
    VkHeadlessSurfaceCreateInfoEXT surface_info = {.sType = VK_STRUCTURE_TYPE_HEADLESS_SURFACE_CREATE_INFO_EXT};
    VkSurfaceKHR surface;
    CHECK(create(instance, &surface_info, NULL, &surface));
    VkSwapchainCreateInfoKHR chain_info = {
        .sType = VK_STRUCTURE_TYPE_SWAPCHAIN_CREATE_INFO_KHR, .surface = surface, .minImageCount = 3,
        .imageFormat = VK_FORMAT_B8G8R8A8_UNORM, .imageExtent = {64, 64}, .imageArrayLayers = 1,
        .imageUsage = VK_IMAGE_USAGE_COLOR_ATTACHMENT_BIT, .preTransform = VK_SURFACE_TRANSFORM_IDENTITY_BIT_KHR,
        .compositeAlpha = VK_COMPOSITE_ALPHA_OPAQUE_BIT_KHR, .presentMode = VK_PRESENT_MODE_FIFO_KHR};
    VkSwapchainKHR chain;
    CHECK(vkCreateSwapchainKHR(device, &chain_info, NULL, &chain));
    VkImage images[8];
    uint32_t count = 8;
    CHECK(vkGetSwapchainImagesKHR(device, chain, &count, images));
    VkCommandBuffer commands[8];
    allocate(commands, count);
    uint32_t rounds = rounds_for(work);
    for (uint32_t i = 0; i < count; i++)
        record(commands[i], rounds, images[i]);

    VkSemaphoreCreateInfo semaphore_info = {.sType = VK_STRUCTURE_TYPE_SEMAPHORE_CREATE_INFO};
    VkSemaphore acquired, drawn[8];
    CHECK(vkCreateSemaphore(device, &semaphore_info, NULL, &acquired));
    for (uint32_t i = 0; i < count; i++)
        CHECK(vkCreateSemaphore(device, &semaphore_info, NULL, &drawn[i]));
    VkFence fence = new_fence(0);

    int room = (int)(seconds * fps) + 1, n = 0;
    double *times = calloc((size_t)room, sizeof *times), sum = 0, next = ms(), begin = next;
    while (n < room && ms() - begin < seconds * 1e3) {
        sleep_until(next);
        double from = ms();
        next = next + 1e3 / fps > from ? next + 1e3 / fps : from;
        uint32_t image;
        CHECK(vkAcquireNextImageKHR(device, chain, UINT64_MAX, acquired, VK_NULL_HANDLE, &image));
        VkPipelineStageFlags stage = VK_PIPELINE_STAGE_ALL_COMMANDS_BIT;
        VkSubmitInfo submit = {.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO, .waitSemaphoreCount = 1,
                               .pWaitSemaphores = &acquired, .pWaitDstStageMask = &stage, .commandBufferCount = 1,
                               .pCommandBuffers = &commands[image], .signalSemaphoreCount = 1,
                               .pSignalSemaphores = &drawn[image]};
        CHECK(vkQueueSubmit(queue, 1, &submit, fence));
        VkPresentInfoKHR present = {.sType = VK_STRUCTURE_TYPE_PRESENT_INFO_KHR, .waitSemaphoreCount = 1,
                                    .pWaitSemaphores = &drawn[image], .swapchainCount = 1, .pSwapchains = &chain,
                                    .pImageIndices = &image};
        CHECK(vkQueuePresentKHR(queue, &present));
        CHECK(vkWaitForFences(device, 1, &fence, VK_TRUE, UINT64_MAX));
        CHECK(vkResetFences(device, 1, &fence));
        times[n] = ms() - from;
        sum += times[n++];
    }
    double lasted = (ms() - begin) / 1e3;
    qsort(times, (size_t)n, sizeof *times, ascending);
    printf("{\"frames\": %d, \"fps\": %.2f, \"mean_ms\": %.3f, \"median_ms\": %.3f, \"p99_ms\": %.3f, \"worst_ms\": %.3f}\n",
           n, n / lasted, sum / n, times[n / 2], times[n * 99 / 100], times[n - 1]);
    CHECK(vkDeviceWaitIdle(device));
    vkDestroySwapchainKHR(device, chain, NULL);
    vkDestroyDevice(device, NULL);
}

/* Four submissions differing in how they are made, so every path is used. */
static void ai(double seconds, uint32_t pieces, double work)
{
    start(0);
    prepare();
    if (pieces < 1 || pieces > MAX_PIECES)
        exit(2);
    VkCommandBuffer commands[MAX_PIECES];
    allocate(commands, pieces);
    uint32_t rounds = rounds_for(work);
    for (uint32_t i = 0; i < pieces; i++)
        record(commands[i], rounds, VK_NULL_HANDLE);
    const char *stall = getenv("PROBE_STALL_MS");
    if (stall) {
        VkCommandBuffer slow;
        allocate(&slow, 1);
        record(slow, rounds_for(atof(stall)), VK_NULL_HANDLE);
        VkSubmitInfo submit = {.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO, .commandBufferCount = 1,
                               .pCommandBuffers = &slow};
        CHECK(vkQueueSubmit(queue, 1, &submit, VK_NULL_HANDLE));
    }
    VkSemaphoreTypeCreateInfo timeline = {.sType = VK_STRUCTURE_TYPE_SEMAPHORE_TYPE_CREATE_INFO,
                                          .semaphoreType = VK_SEMAPHORE_TYPE_TIMELINE};
    VkSemaphoreCreateInfo semaphore_info = {.sType = VK_STRUCTURE_TYPE_SEMAPHORE_CREATE_INFO, .pNext = &timeline};
    VkSemaphore done;
    CHECK(vkCreateSemaphore(device, &semaphore_info, NULL, &done));
    VkFence fence = new_fence(0);
    uint64_t round = 0;
    double begin = ms();
    while (ms() - begin < seconds * 1e3) {
        uint64_t before = round++;
        if (round % 4 == 0) {
            VkCommandBufferSubmitInfo each[MAX_PIECES];
            for (uint32_t i = 0; i < pieces; i++)
                each[i] = (VkCommandBufferSubmitInfo){.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_SUBMIT_INFO,
                                                      .commandBuffer = commands[i]};
            VkSemaphoreSubmitInfo wait = {.sType = VK_STRUCTURE_TYPE_SEMAPHORE_SUBMIT_INFO, .semaphore = done,
                                          .value = before, .stageMask = VK_PIPELINE_STAGE_2_ALL_COMMANDS_BIT};
            VkSemaphoreSubmitInfo signal = wait;
            signal.value = round;
            VkSubmitInfo2 submit = {.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO_2, .waitSemaphoreInfoCount = 1,
                                    .pWaitSemaphoreInfos = &wait, .commandBufferInfoCount = pieces,
                                    .pCommandBufferInfos = each, .signalSemaphoreInfoCount = 1,
                                    .pSignalSemaphoreInfos = &signal};
            CHECK(vkQueueSubmit2(queue, 1, &submit, round % 8 ? fence : VK_NULL_HANDLE));
        } else {
            VkPipelineStageFlags stage = VK_PIPELINE_STAGE_ALL_COMMANDS_BIT;
            VkTimelineSemaphoreSubmitInfo values = {.sType = VK_STRUCTURE_TYPE_TIMELINE_SEMAPHORE_SUBMIT_INFO,
                                                    .waitSemaphoreValueCount = 1, .pWaitSemaphoreValues = &before,
                                                    .signalSemaphoreValueCount = 1, .pSignalSemaphoreValues = &round};
            VkSubmitInfo submit = {.sType = VK_STRUCTURE_TYPE_SUBMIT_INFO, .pNext = &values, .waitSemaphoreCount = 1,
                                   .pWaitSemaphores = &done, .pWaitDstStageMask = &stage,
                                   .commandBufferCount = pieces, .pCommandBuffers = commands,
                                   .signalSemaphoreCount = 1, .pSignalSemaphores = &done};
            CHECK(vkQueueSubmit(queue, 1, &submit, round % 8 ? fence : VK_NULL_HANDLE));
        }
        VkSemaphoreWaitInfo until = {.sType = VK_STRUCTURE_TYPE_SEMAPHORE_WAIT_INFO, .semaphoreCount = 1,
                                     .pSemaphores = &done, .pValues = &round};
        CHECK(vkWaitSemaphores(device, &until, UINT64_MAX));
        if (round % 8) {
            CHECK(vkWaitForFences(device, 1, &fence, VK_TRUE, UINT64_MAX));
            CHECK(vkResetFences(device, 1, &fence));
        }
    }
    double lasted = (ms() - begin) / 1e3;
    printf("{\"pieces\": %llu, \"per_second\": %.1f}\n", (unsigned long long)round * pieces,
           (double)round * pieces / lasted);
    CHECK(vkDeviceWaitIdle(device));
    vkDestroyDevice(device, NULL);
}

int main(int argc, char **argv)
{
    if (argc == 5 && !strcmp(argv[1], "game"))
        game(atof(argv[2]), atof(argv[3]), atof(argv[4]));
    else if (argc == 5 && !strcmp(argv[1], "ai"))
        ai(atof(argv[2]), (uint32_t)atoi(argv[3]), atof(argv[4]));
    else
        return fprintf(stderr, "usage: probe game SECONDS FPS WORK_MS | probe ai SECONDS PIECES WORK_MS\n"), 2;
    return 0;
}
