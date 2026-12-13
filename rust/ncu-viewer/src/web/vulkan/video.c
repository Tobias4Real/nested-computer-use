// Direct Vulkan Video backend. The Rust stream worker owns one of these per
// capture allocation. All Vulkan handles are private to that thread.
#define _GNU_SOURCE
#include <vulkan/vulkan.h>
#include <stdbool.h>
#include <stdlib.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>
#include <fcntl.h>

#define CHECK(call)                                                                                          \
    do {                                                                                                     \
        VkResult r_ = (call);                                                                                \
        if (r_ != VK_SUCCESS) {                                                                              \
            fprintf(stderr, "ncu Vulkan: %s: %d\n", #call, r_);                                              \
            return false;                                                                                    \
        }                                                                                                    \
    } while (0)
#define REQUIRE(test)                                                                                        \
    do {                                                                                                     \
        if (!(test)) {                                                                                       \
            fprintf(stderr, "ncu Vulkan: unsupported %s\n", #test);                                          \
            return false;                                                                                    \
        }                                                                                                    \
    } while (0)
#define COUNT(x) (sizeof(x) / sizeof((x)[0]))
#define NV12 VK_FORMAT_G8_B8R8_2PLANE_420_UNORM
#define DMA VK_EXTERNAL_MEMORY_HANDLE_TYPE_DMA_BUF_BIT_EXT
#define OUTPUT_SIZE (16u << 20)
#define T(type) .sType = VK_STRUCTURE_TYPE_##type
#define VIDEO_FUNCTIONS(X)                                                                                   \
    X(CreateVideoSessionKHR)                                                                                 \
    X(DestroyVideoSessionKHR) X(GetVideoSessionMemoryRequirementsKHR) X(BindVideoSessionMemoryKHR)           \
        X(CreateVideoSessionParametersKHR) X(DestroyVideoSessionParametersKHR)                               \
            X(GetEncodedVideoSessionParametersKHR) X(CmdBeginVideoCodingKHR) X(CmdEndVideoCodingKHR)         \
                X(CmdControlVideoCodingKHR) X(CmdEncodeVideoKHR) X(GetMemoryFdPropertiesKHR)

struct image {
    VkImage handle;
    VkImageView view;
    VkDeviceMemory memory;
};
struct buffer {
    VkBuffer handle;
    VkDeviceMemory memory;
};
struct queue {
    uint32_t family;
    VkQueue handle;
    VkCommandPool pool;
    VkCommandBuffer cmd;
};
struct geometry {
    uint32_t width, height, stride, pitch, rows, rgba, inverted;
};
struct video {
    VkInstance instance;
    VkPhysicalDevice gpu;
    VkDevice dev;
#define DECLARE(name) PFN_vk##name name;
    VIDEO_FUNCTIONS(DECLARE)
#undef DECLARE
    struct queue compute, encode;
    VkFence fence;
    VkSemaphore ready;
    VkQueryPool query;
    VkDescriptorSetLayout layout;
    VkDescriptorPool pool;
    VkDescriptorSet set;
    VkPipelineLayout pipeline_layout;
    VkPipeline pipeline;
    VkVideoSessionKHR session;
    VkVideoSessionParametersKHR params;
    VkDeviceMemory memory[32];
    VkVideoProfileInfoKHR profile;
    VkVideoEncodeH264ProfileInfoKHR h264;
    VkVideoEncodeAV1ProfileInfoKHR av1;
    VkVideoProfileListInfoKHR profiles;
    struct buffer input, yuv, output;
    struct image src, dpb;
    struct geometry geo;
    VkExtent2D coded;
    bool is_av1;
    uint32_t frame;
    uint8_t header[4096];
    size_t header_size;
    void *mapped;
    StdVideoEncodeAV1ReferenceInfo av_refs[2];
    StdVideoEncodeH264ReferenceInfo h_refs[2];
};

static uint32_t align_up(uint32_t x, uint32_t a) {
    return (x + a - 1) / a * a;
}

static bool open_device(struct video *v, uint32_t major, uint32_t minor) {
    VkApplicationInfo app = {T(APPLICATION_INFO), .pApplicationName = "NCU",
                             .apiVersion = VK_API_VERSION_1_3};
    VkInstanceCreateInfo info = {T(INSTANCE_CREATE_INFO), .pApplicationInfo = &app};
    CHECK(vkCreateInstance(&info, NULL, &v->instance));
    VkPhysicalDevice devices[32];
    uint32_t n = COUNT(devices);
    CHECK(vkEnumeratePhysicalDevices(v->instance, &n, devices));
    for (uint32_t i = 0; i < n; i++) {
        VkPhysicalDeviceDrmPropertiesEXT drm = {T(PHYSICAL_DEVICE_DRM_PROPERTIES_EXT)};
        VkPhysicalDeviceProperties2 p = {T(PHYSICAL_DEVICE_PROPERTIES_2), .pNext = &drm};
        vkGetPhysicalDeviceProperties2(devices[i], &p);
        if (drm.hasRender && drm.renderMajor == major && drm.renderMinor == minor &&
            p.properties.apiVersion >= VK_API_VERSION_1_3) {
            v->gpu = devices[i];
            break;
        }
    }
    REQUIRE(v->gpu);
    uint32_t count = 0;
    vkGetPhysicalDeviceQueueFamilyProperties2(v->gpu, &count, NULL);
    REQUIRE(count && count <= 64);
    VkQueueFamilyProperties2 families[64];
    VkQueueFamilyVideoPropertiesKHR video[64];
    for (uint32_t i = 0; i < count; i++) {
        video[i] =
            (VkQueueFamilyVideoPropertiesKHR){T(QUEUE_FAMILY_VIDEO_PROPERTIES_KHR)};
        families[i] = (VkQueueFamilyProperties2){T(QUEUE_FAMILY_PROPERTIES_2), .pNext = &video[i]};
    }
    vkGetPhysicalDeviceQueueFamilyProperties2(v->gpu, &count, families);
    v->compute.family = v->encode.family = UINT32_MAX;
    for (uint32_t i = 0; i < count; i++) {
        if (families[i].queueFamilyProperties.queueFlags & VK_QUEUE_COMPUTE_BIT)
            v->compute.family = i;
        if (video[i].videoCodecOperations & v->profile.videoCodecOperation)
            v->encode.family = i;
    }
    REQUIRE(v->compute.family < count && v->encode.family < count);
    float priority = 1;
    VkDeviceQueueCreateInfo queues[2] = {{T(DEVICE_QUEUE_CREATE_INFO), .queueFamilyIndex = v->compute.family,
                                          .queueCount = 1, .pQueuePriorities = &priority},
                                         {T(DEVICE_QUEUE_CREATE_INFO), .queueFamilyIndex = v->encode.family,
                                          .queueCount = 1, .pQueuePriorities = &priority}};
    const char *extensions[] = {"VK_KHR_video_queue",
                                "VK_KHR_video_encode_queue",
                                v->is_av1 ? "VK_KHR_video_encode_av1" : "VK_KHR_video_encode_h264",
                                "VK_KHR_external_memory_fd",
                                "VK_EXT_external_memory_dma_buf",
                                "VK_EXT_queue_family_foreign"};
    VkPhysicalDeviceVideoEncodeAV1FeaturesKHR av1 = {T(PHYSICAL_DEVICE_VIDEO_ENCODE_AV1_FEATURES_KHR),
                                                     .videoEncodeAV1 = VK_TRUE};
    VkPhysicalDeviceSynchronization2Features sync = {T(PHYSICAL_DEVICE_SYNCHRONIZATION_2_FEATURES),
                                                     .pNext = v->is_av1 ? &av1 : NULL,
                                                     .synchronization2 = VK_TRUE};
    VkPhysicalDeviceFeatures2 features = {T(PHYSICAL_DEVICE_FEATURES_2), .pNext = &sync};
    vkGetPhysicalDeviceFeatures2(v->gpu, &features);
    REQUIRE(sync.synchronization2 && (!v->is_av1 || av1.videoEncodeAV1));
    VkPhysicalDeviceExternalBufferInfo external = {T(PHYSICAL_DEVICE_EXTERNAL_BUFFER_INFO),
                                                   .usage = VK_BUFFER_USAGE_STORAGE_BUFFER_BIT,
                                                   .handleType = DMA};
    VkExternalBufferProperties props = {T(EXTERNAL_BUFFER_PROPERTIES)};
    vkGetPhysicalDeviceExternalBufferProperties(v->gpu, &external, &props);
    VkExternalMemoryFeatureFlags flags = props.externalMemoryProperties.externalMemoryFeatures;
    REQUIRE((flags & VK_EXTERNAL_MEMORY_FEATURE_IMPORTABLE_BIT) &&
            !(flags & VK_EXTERNAL_MEMORY_FEATURE_DEDICATED_ONLY_BIT));
    VkDeviceCreateInfo device = {T(DEVICE_CREATE_INFO),
                                 .pNext = &sync,
                                 .queueCreateInfoCount = v->compute.family == v->encode.family ? 1 : 2,
                                 .pQueueCreateInfos = queues,
                                 .enabledExtensionCount = COUNT(extensions),
                                 .ppEnabledExtensionNames = extensions};
    CHECK(vkCreateDevice(v->gpu, &device, NULL, &v->dev));
#define LOAD(name)                                                                                           \
    v->name = (PFN_vk##name)vkGetDeviceProcAddr(v->dev, "vk" #name);                                         \
    REQUIRE(v->name);
    VIDEO_FUNCTIONS(LOAD)
#undef LOAD
    struct queue *qs[] = {&v->compute, &v->encode};
    for (size_t i = 0; i < COUNT(qs); i++) {
        struct queue *q = qs[i];
        vkGetDeviceQueue(v->dev, q->family, 0, &q->handle);
        VkCommandPoolCreateInfo pool = {T(COMMAND_POOL_CREATE_INFO), .queueFamilyIndex = q->family};
        CHECK(vkCreateCommandPool(v->dev, &pool, NULL, &q->pool));
        VkCommandBufferAllocateInfo alloc = {T(COMMAND_BUFFER_ALLOCATE_INFO), .commandPool = q->pool,
                                             .commandBufferCount = 1};
        CHECK(vkAllocateCommandBuffers(v->dev, &alloc, &q->cmd));
    }
    VkFenceCreateInfo fence = {T(FENCE_CREATE_INFO)};
    CHECK(vkCreateFence(v->dev, &fence, NULL, &v->fence));
    VkSemaphoreCreateInfo sem = {T(SEMAPHORE_CREATE_INFO)};
    CHECK(vkCreateSemaphore(v->dev, &sem, NULL, &v->ready));
    return true;
}

static bool allocate(struct video *v, VkMemoryRequirements req, VkMemoryPropertyFlags flags, int fd,
                     VkDeviceMemory *out) {
    VkPhysicalDeviceMemoryProperties props;
    vkGetPhysicalDeviceMemoryProperties(v->gpu, &props);
    VkImportMemoryFdInfoKHR import = {T(IMPORT_MEMORY_FD_INFO_KHR), .handleType = DMA};
    if (fd >= 0) {
        VkMemoryFdPropertiesKHR p = {T(MEMORY_FD_PROPERTIES_KHR)};
        CHECK(v->GetMemoryFdPropertiesKHR(v->dev, DMA, fd, &p));
        req.memoryTypeBits &= p.memoryTypeBits;
    }
    for (uint32_t i = 0; i < props.memoryTypeCount; i++) {
        if (!(req.memoryTypeBits & (1u << i)) || (props.memoryTypes[i].propertyFlags & flags) != flags)
            continue;
        VkMemoryAllocateInfo a = {T(MEMORY_ALLOCATE_INFO), .allocationSize = req.size, .memoryTypeIndex = i};
        if (fd >= 0) {
            import.fd = fcntl(fd, F_DUPFD_CLOEXEC, 0);
            REQUIRE(import.fd >= 0);
            a.pNext = &import;
        }
        VkResult result = vkAllocateMemory(v->dev, &a, NULL, out);
        if (result != VK_SUCCESS && fd >= 0)
            close(import.fd);
        CHECK(result);
        return true;
    }
    return false;
}

static bool buffer(struct video *v, struct buffer *b, VkDeviceSize size, VkBufferUsageFlags usage, int fd) {
    VkExternalMemoryBufferCreateInfo external = {T(EXTERNAL_MEMORY_BUFFER_CREATE_INFO), .handleTypes = DMA};
    bool output = b == &v->output;
    VkBufferCreateInfo info = {T(BUFFER_CREATE_INFO), .size = size, .usage = usage};
    if (fd >= 0)
        info.pNext = &external;
    if (output)
        info.pNext = &v->profiles;
    CHECK(vkCreateBuffer(v->dev, &info, NULL, &b->handle));
    VkMemoryRequirements req;
    vkGetBufferMemoryRequirements(v->dev, b->handle, &req);
    VkMemoryPropertyFlags flags =
        output    ? VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT | VK_MEMORY_PROPERTY_HOST_COHERENT_BIT
        : fd >= 0 ? 0
                  : VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT;
    if (!allocate(v, req, flags, fd, &b->memory))
        return false;
    CHECK(vkBindBufferMemory(v->dev, b->handle, b->memory, 0));
    if (output)
        CHECK(vkMapMemory(v->dev, b->memory, 0, size, 0, &v->mapped));
    return true;
}

static bool image(struct video *v, struct image *im, bool dpb) {
    uint32_t families[] = {v->compute.family, v->encode.family};
    VkImageCreateInfo ci = {T(IMAGE_CREATE_INFO),
                            .pNext = &v->profiles,
                            .imageType = VK_IMAGE_TYPE_2D,
                            .format = NV12,
                            .extent = {v->geo.pitch, v->geo.rows, 1},
                            .mipLevels = 1,
                            .arrayLayers = dpb ? 2 : 1,
                            .samples = VK_SAMPLE_COUNT_1_BIT,
                            .usage = dpb ? VK_IMAGE_USAGE_VIDEO_ENCODE_DPB_BIT_KHR
                                         : VK_IMAGE_USAGE_VIDEO_ENCODE_SRC_BIT_KHR |
                                               VK_IMAGE_USAGE_TRANSFER_DST_BIT};
    if (!dpb && families[0] != families[1]) {
        ci.sharingMode = VK_SHARING_MODE_CONCURRENT;
        ci.queueFamilyIndexCount = 2;
        ci.pQueueFamilyIndices = families;
    }
    PFN_vkGetPhysicalDeviceVideoFormatPropertiesKHR formats =
        (PFN_vkGetPhysicalDeviceVideoFormatPropertiesKHR)vkGetInstanceProcAddr(
            v->instance, "vkGetPhysicalDeviceVideoFormatPropertiesKHR");
    REQUIRE(formats);
    VkPhysicalDeviceVideoFormatInfoKHR query = {T(PHYSICAL_DEVICE_VIDEO_FORMAT_INFO_KHR),
                                                .pNext = &v->profiles, .imageUsage = ci.usage};
    VkVideoFormatPropertiesKHR choices[64];
    uint32_t count = COUNT(choices);
    for (uint32_t i = 0; i < count; i++)
        choices[i] = (VkVideoFormatPropertiesKHR){T(VIDEO_FORMAT_PROPERTIES_KHR)};
    CHECK(formats(v->gpu, &query, &count, choices));
    bool supported = false;
    for (uint32_t i = 0; i < count; i++) {
        if (choices[i].format == NV12 && choices[i].imageType == ci.imageType &&
            choices[i].imageTiling == ci.tiling) {
            supported = true;
            break;
        }
    }
    REQUIRE(supported);
    CHECK(vkCreateImage(v->dev, &ci, NULL, &im->handle));
    VkMemoryRequirements req;
    vkGetImageMemoryRequirements(v->dev, im->handle, &req);
    if (!allocate(v, req, VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT, -1, &im->memory))
        return false;
    CHECK(vkBindImageMemory(v->dev, im->handle, im->memory, 0));
    VkImageViewCreateInfo view = {T(IMAGE_VIEW_CREATE_INFO), .image = im->handle, .format = NV12,
                                  .viewType = dpb ? VK_IMAGE_VIEW_TYPE_2D_ARRAY : VK_IMAGE_VIEW_TYPE_2D,
                                  .subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, ci.arrayLayers}};
    CHECK(vkCreateImageView(v->dev, &view, NULL, &im->view));
    return true;
}

#include "codecs.h"

static bool session(struct video *v) {
    PFN_vkGetPhysicalDeviceVideoCapabilitiesKHR get_caps =
        (PFN_vkGetPhysicalDeviceVideoCapabilitiesKHR)vkGetInstanceProcAddr(
            v->instance, "vkGetPhysicalDeviceVideoCapabilitiesKHR");
    REQUIRE(get_caps);
    VkVideoEncodeAV1CapabilitiesKHR a = {T(VIDEO_ENCODE_AV1_CAPABILITIES_KHR)};
    VkVideoEncodeH264CapabilitiesKHR h = {T(VIDEO_ENCODE_H264_CAPABILITIES_KHR)};
    VkVideoEncodeCapabilitiesKHR enc = {T(VIDEO_ENCODE_CAPABILITIES_KHR),
                                        .pNext = v->is_av1 ? (void *)&a : (void *)&h};
    VkVideoCapabilitiesKHR caps = {T(VIDEO_CAPABILITIES_KHR), .pNext = &enc};
    CHECK(get_caps(v->gpu, &v->profile, &caps));
    REQUIRE(caps.maxDpbSlots >= 2 && caps.maxActiveReferencePictures >= 1);
    REQUIRE(enc.rateControlModes & VK_VIDEO_ENCODE_RATE_CONTROL_MODE_DISABLED_BIT_KHR);
    REQUIRE(enc.supportedEncodeFeedbackFlags & VK_VIDEO_ENCODE_FEEDBACK_BITSTREAM_BYTES_WRITTEN_BIT_KHR);
    struct geometry *g = &v->geo;
    if (v->is_av1) {
        REQUIRE(a.maxSingleReferenceCount && (a.singleReferenceNameMask & 1) &&
                (a.superblockSizes & VK_VIDEO_ENCODE_AV1_SUPERBLOCK_SIZE_64_BIT_KHR));
        REQUIRE(!a.requiresGopRemainingFrames && a.minQIndex <= AV_Q && a.maxQIndex >= AV_Q);
        REQUIRE(a.codedPictureAlignment.width && a.codedPictureAlignment.height);
        v->coded = (VkExtent2D){align_up(g->width, a.codedPictureAlignment.width),
                                align_up(g->height, a.codedPictureAlignment.height)};
        // One 64x64-superblock tile, up to AV1 level 5.1.
        REQUIRE(v->coded.width <= 4096 && v->coded.height <= 4352 &&
                v->coded.width * v->coded.height <= 8912896);
        REQUIRE(a.maxLevel >= (hd(v) ? STD_VIDEO_AV1_LEVEL_4_0 : STD_VIDEO_AV1_LEVEL_5_1));
    } else {
        REQUIRE(h.maxPPictureL0ReferenceCount && !h.requiresGopRemainingFrames && h.minQp <= H_Q &&
                h.maxQp >= H_Q);
        v->coded = (VkExtent2D){align_up(g->width, 16), align_up(g->height, 16)};
        REQUIRE(v->coded.width * v->coded.height <= 36864 * 256 && v->coded.width <= 8192 &&
                v->coded.height <= 8192);
        REQUIRE(h.maxLevelIdc >= (hd(v) ? STD_VIDEO_H264_LEVEL_IDC_4_0 : STD_VIDEO_H264_LEVEL_IDC_5_1));
    }
    REQUIRE(v->coded.width >= caps.minCodedExtent.width && v->coded.height >= caps.minCodedExtent.height &&
            v->coded.width <= caps.maxCodedExtent.width && v->coded.height <= caps.maxCodedExtent.height);
    REQUIRE(caps.pictureAccessGranularity.width && caps.pictureAccessGranularity.height);
    g->pitch = align_up(align_up(v->coded.width, 4), caps.pictureAccessGranularity.width);
    g->rows = align_up(align_up(v->coded.height, 2), caps.pictureAccessGranularity.height);
    VkVideoSessionCreateInfoKHR ci = {T(VIDEO_SESSION_CREATE_INFO_KHR),
                                      .queueFamilyIndex = v->encode.family,
                                      .pVideoProfile = &v->profile,
                                      .pictureFormat = NV12,
                                      .maxCodedExtent = v->coded,
                                      .referencePictureFormat = NV12,
                                      .maxDpbSlots = 2,
                                      .maxActiveReferencePictures = 1,
                                      .pStdHeaderVersion = &caps.stdHeaderVersion};
    CHECK(v->CreateVideoSessionKHR(v->dev, &ci, NULL, &v->session));
    VkVideoSessionMemoryRequirementsKHR req[COUNT(v->memory)];
    VkBindVideoSessionMemoryInfoKHR bind[COUNT(v->memory)];
    uint32_t n = COUNT(req);
    for (uint32_t i = 0; i < n; i++)
        req[i] = (VkVideoSessionMemoryRequirementsKHR){T(VIDEO_SESSION_MEMORY_REQUIREMENTS_KHR)};
    CHECK(v->GetVideoSessionMemoryRequirementsKHR(v->dev, v->session, &n, req));
    for (uint32_t i = 0; i < n; i++) {
        if (!allocate(v, req[i].memoryRequirements, VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT, -1, &v->memory[i]))
            return false;
        bind[i] = (VkBindVideoSessionMemoryInfoKHR){
            T(BIND_VIDEO_SESSION_MEMORY_INFO_KHR), .memoryBindIndex = req[i].memoryBindIndex,
            .memory = v->memory[i], .memorySize = req[i].memoryRequirements.size};
    }
    if (n)
        CHECK(v->BindVideoSessionMemoryKHR(v->dev, v->session, n, bind));
    if (!parameters(v))
        return false;
    VkVideoEncodeH264SessionParametersGetInfoKHR hget = {T(VIDEO_ENCODE_H264_SESSION_PARAMETERS_GET_INFO_KHR),
                                                         .writeStdSPS = true, .writeStdPPS = true};
    VkVideoEncodeSessionParametersGetInfoKHR get = {T(VIDEO_ENCODE_SESSION_PARAMETERS_GET_INFO_KHR),
                                                    .pNext = v->is_av1 ? NULL : &hget,
                                                    .videoSessionParameters = v->params};
    VkVideoEncodeSessionParametersFeedbackInfoKHR feedback = {
        T(VIDEO_ENCODE_SESSION_PARAMETERS_FEEDBACK_INFO_KHR)};
    v->header_size = sizeof(v->header);
    CHECK(v->GetEncodedVideoSessionParametersKHR(v->dev, &get, &feedback, &v->header_size, v->header));
    REQUIRE(v->header_size && v->header_size <= sizeof(v->header));
    VkQueryPoolVideoEncodeFeedbackCreateInfoKHR fb = {
        T(QUERY_POOL_VIDEO_ENCODE_FEEDBACK_CREATE_INFO_KHR), .pNext = &v->profile,
        .encodeFeedbackFlags = VK_VIDEO_ENCODE_FEEDBACK_BITSTREAM_BYTES_WRITTEN_BIT_KHR};
    VkQueryPoolCreateInfo pool = {T(QUERY_POOL_CREATE_INFO), .pNext = &fb,
                                  .queryType = VK_QUERY_TYPE_VIDEO_ENCODE_FEEDBACK_KHR, .queryCount = 1};
    CHECK(vkCreateQueryPool(v->dev, &pool, NULL, &v->query));
    return true;
}

static bool pipeline(struct video *v, const uint32_t *code, size_t len) {
    VkDescriptorSetLayoutBinding bindings[2];
    for (uint32_t i = 0; i < 2; i++)
        bindings[i] = (VkDescriptorSetLayoutBinding){.binding = i,
                                                     .descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,
                                                     .descriptorCount = 1,
                                                     .stageFlags = VK_SHADER_STAGE_COMPUTE_BIT};
    VkDescriptorSetLayoutCreateInfo layout = {T(DESCRIPTOR_SET_LAYOUT_CREATE_INFO), .bindingCount = 2,
                                              .pBindings = bindings};
    CHECK(vkCreateDescriptorSetLayout(v->dev, &layout, NULL, &v->layout));
    VkDescriptorPoolSize size = {VK_DESCRIPTOR_TYPE_STORAGE_BUFFER, 2};
    VkDescriptorPoolCreateInfo pool = {T(DESCRIPTOR_POOL_CREATE_INFO), .maxSets = 1, .poolSizeCount = 1,
                                       .pPoolSizes = &size};
    CHECK(vkCreateDescriptorPool(v->dev, &pool, NULL, &v->pool));
    VkDescriptorSetAllocateInfo alloc = {T(DESCRIPTOR_SET_ALLOCATE_INFO), .descriptorPool = v->pool,
                                         .descriptorSetCount = 1, .pSetLayouts = &v->layout};
    CHECK(vkAllocateDescriptorSets(v->dev, &alloc, &v->set));
    VkDescriptorBufferInfo buffers[] = {{v->input.handle, 0, VK_WHOLE_SIZE},
                                        {v->yuv.handle, 0, VK_WHOLE_SIZE}};
    VkWriteDescriptorSet writes[2];
    for (uint32_t i = 0; i < 2; i++)
        writes[i] = (VkWriteDescriptorSet){T(WRITE_DESCRIPTOR_SET),
                                           .dstSet = v->set,
                                           .dstBinding = i,
                                           .descriptorCount = 1,
                                           .descriptorType = VK_DESCRIPTOR_TYPE_STORAGE_BUFFER,
                                           .pBufferInfo = &buffers[i]};
    vkUpdateDescriptorSets(v->dev, 2, writes, 0, NULL);
    VkPushConstantRange range = {VK_SHADER_STAGE_COMPUTE_BIT, 0, sizeof(v->geo)};
    VkPipelineLayoutCreateInfo pl = {T(PIPELINE_LAYOUT_CREATE_INFO), .setLayoutCount = 1,
                                     .pSetLayouts = &v->layout, .pushConstantRangeCount = 1,
                                     .pPushConstantRanges = &range};
    CHECK(vkCreatePipelineLayout(v->dev, &pl, NULL, &v->pipeline_layout));
    VkShaderModuleCreateInfo shader = {T(SHADER_MODULE_CREATE_INFO), .codeSize = len, .pCode = code};
    VkShaderModule module;
    CHECK(vkCreateShaderModule(v->dev, &shader, NULL, &module));
    VkComputePipelineCreateInfo ci = {T(COMPUTE_PIPELINE_CREATE_INFO), .layout = v->pipeline_layout,
                                      .stage = {T(PIPELINE_SHADER_STAGE_CREATE_INFO),
                                                .stage = VK_SHADER_STAGE_COMPUTE_BIT, .module = module,
                                                .pName = "main"}};
    VkResult result = vkCreateComputePipelines(v->dev, VK_NULL_HANDLE, 1, &ci, NULL, &v->pipeline);
    vkDestroyShaderModule(v->dev, module, NULL);
    CHECK(result);
    return true;
}

// Ownership of the linear DMA-BUF alternates between wlroots and compute.
// The caller polls the implicit writer fence before submission. The encode
// fence covers the release, so the next capture can reuse this buffer.
static void ownership(struct video *v, bool acquire) {
    VkBufferMemoryBarrier2 b = {
        T(BUFFER_MEMORY_BARRIER_2),
        .buffer = v->input.handle,
        .size = VK_WHOLE_SIZE,
        .srcQueueFamilyIndex = acquire ? VK_QUEUE_FAMILY_FOREIGN_EXT : v->compute.family,
        .dstQueueFamilyIndex = acquire ? v->compute.family : VK_QUEUE_FAMILY_FOREIGN_EXT,
        .srcStageMask = acquire ? 0 : VK_PIPELINE_STAGE_2_COMPUTE_SHADER_BIT,
        .srcAccessMask = acquire ? 0 : VK_ACCESS_2_SHADER_READ_BIT,
        .dstStageMask = acquire ? VK_PIPELINE_STAGE_2_COMPUTE_SHADER_BIT : 0,
        .dstAccessMask = acquire ? VK_ACCESS_2_SHADER_READ_BIT : 0};
    VkDependencyInfo dep = {T(DEPENDENCY_INFO), .bufferMemoryBarrierCount = 1, .pBufferMemoryBarriers = &b};
    vkCmdPipelineBarrier2(v->compute.cmd, &dep);
}

static void transition(VkCommandBuffer cmd, VkImage image, VkImageLayout from, VkImageLayout to) {
    bool copy = to == VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL;
    bool dpb = to == VK_IMAGE_LAYOUT_VIDEO_ENCODE_DPB_KHR;
    VkImageMemoryBarrier2 b = {
        T(IMAGE_MEMORY_BARRIER_2),
        .image = image,
        .oldLayout = from,
        .newLayout = to,
        .srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
        .dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
        .subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, dpb ? 2 : 1},
        .srcStageMask =
            from == VK_IMAGE_LAYOUT_VIDEO_ENCODE_DPB_KHR ? VK_PIPELINE_STAGE_2_VIDEO_ENCODE_BIT_KHR : 0,
        .srcAccessMask =
            from == VK_IMAGE_LAYOUT_VIDEO_ENCODE_DPB_KHR ? VK_ACCESS_2_VIDEO_ENCODE_WRITE_BIT_KHR : 0,
        .dstStageMask = copy ? VK_PIPELINE_STAGE_2_TRANSFER_BIT : VK_PIPELINE_STAGE_2_VIDEO_ENCODE_BIT_KHR,
        .dstAccessMask = copy ? VK_ACCESS_2_TRANSFER_WRITE_BIT
                              : VK_ACCESS_2_VIDEO_ENCODE_READ_BIT_KHR |
                                    (dpb ? VK_ACCESS_2_VIDEO_ENCODE_WRITE_BIT_KHR : 0)};
    VkDependencyInfo dep = {T(DEPENDENCY_INFO), .imageMemoryBarrierCount = 1, .pImageMemoryBarriers = &b};
    vkCmdPipelineBarrier2(cmd, &dep);
}

static bool convert(struct video *v) {
    VkCommandBuffer cmd = v->compute.cmd;
    VkCommandBufferBeginInfo begin = {T(COMMAND_BUFFER_BEGIN_INFO)};
    CHECK(vkBeginCommandBuffer(cmd, &begin));
    ownership(v, true);
    vkCmdBindPipeline(cmd, VK_PIPELINE_BIND_POINT_COMPUTE, v->pipeline);
    vkCmdBindDescriptorSets(cmd, VK_PIPELINE_BIND_POINT_COMPUTE, v->pipeline_layout, 0, 1, &v->set, 0, NULL);
    vkCmdPushConstants(cmd, v->pipeline_layout, VK_SHADER_STAGE_COMPUTE_BIT, 0, sizeof(v->geo), &v->geo);
    uint32_t w = v->geo.pitch, h = v->geo.rows;
    vkCmdDispatch(cmd, (w + 31) / 32, (h + 15) / 16, 1);
    ownership(v, false);
    VkMemoryBarrier2 b = {T(MEMORY_BARRIER_2), .srcStageMask = VK_PIPELINE_STAGE_2_COMPUTE_SHADER_BIT,
                          .srcAccessMask = VK_ACCESS_2_SHADER_WRITE_BIT,
                          .dstStageMask = VK_PIPELINE_STAGE_2_TRANSFER_BIT,
                          .dstAccessMask = VK_ACCESS_2_TRANSFER_READ_BIT};
    VkDependencyInfo dep = {T(DEPENDENCY_INFO), .memoryBarrierCount = 1, .pMemoryBarriers = &b};
    vkCmdPipelineBarrier2(cmd, &dep);
    transition(cmd, v->src.handle, VK_IMAGE_LAYOUT_UNDEFINED, VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL);
    VkBufferImageCopy planes[] = {
        {.imageSubresource = {VK_IMAGE_ASPECT_PLANE_0_BIT, 0, 0, 1}, .imageExtent = {w, h, 1}},
        {.bufferOffset = w * h,
         .imageSubresource = {VK_IMAGE_ASPECT_PLANE_1_BIT, 0, 0, 1},
         .imageExtent = {w / 2, h / 2, 1}}};
    vkCmdCopyBufferToImage(cmd, v->yuv.handle, v->src.handle, VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL, 2,
                           planes);
    CHECK(vkEndCommandBuffer(cmd));
    return true;
}

static bool record(struct video *v) {
    VkCommandBuffer cmd = v->encode.cmd;
    CHECK(vkResetCommandPool(v->dev, v->encode.pool, 0));
    VkCommandBufferBeginInfo start = {T(COMMAND_BUFFER_BEGIN_INFO),
                                      .flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT};
    CHECK(vkBeginCommandBuffer(cmd, &start));
    vkCmdResetQueryPool(cmd, v->query, 0, 1);
    transition(cmd, v->src.handle, VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL,
               VK_IMAGE_LAYOUT_VIDEO_ENCODE_SRC_KHR);
    transition(cmd, v->dpb.handle,
               v->frame ? VK_IMAGE_LAYOUT_VIDEO_ENCODE_DPB_KHR : VK_IMAGE_LAYOUT_UNDEFINED,
               VK_IMAGE_LAYOUT_VIDEO_ENCODE_DPB_KHR);
    uint32_t n = v->frame % GOP, cur = n % 2, prev = cur ^ 1;
    VkVideoPictureResourceInfoKHR pics[2];
    VkVideoReferenceSlotInfoKHR slots[2];
    for (int i = 0; i < 2; i++) {
        pics[i] = (VkVideoPictureResourceInfoKHR){T(VIDEO_PICTURE_RESOURCE_INFO_KHR), .codedExtent = v->coded,
                                                  .baseArrayLayer = i, .imageViewBinding = v->dpb.view};
        slots[i] = (VkVideoReferenceSlotInfoKHR){T(VIDEO_REFERENCE_SLOT_INFO_KHR),
                                                 .slotIndex = n && i == (int)prev ? i : -1,
                                                 .pPictureResource = &pics[i]};
    }
    VkVideoEncodeRateControlInfoKHR rate = {T(VIDEO_ENCODE_RATE_CONTROL_INFO_KHR),
                                            .rateControlMode =
                                                VK_VIDEO_ENCODE_RATE_CONTROL_MODE_DISABLED_BIT_KHR};
    VkVideoBeginCodingInfoKHR begin = {
        T(VIDEO_BEGIN_CODING_INFO_KHR), .videoSession = v->session, .videoSessionParameters = v->params,
        .referenceSlotCount = 2,        .pReferenceSlots = slots,   .pNext = v->frame ? &rate : NULL};
    v->CmdBeginVideoCodingKHR(cmd, &begin);
    if (!n) {
        VkVideoCodingControlInfoKHR ctrl = {T(VIDEO_CODING_CONTROL_INFO_KHR), .pNext = &rate,
                                            .flags = VK_VIDEO_CODING_CONTROL_RESET_BIT_KHR |
                                                     VK_VIDEO_CODING_CONTROL_ENCODE_RATE_CONTROL_BIT_KHR};
        v->CmdControlVideoCodingKHR(cmd, &ctrl);
    }
    slots[cur].slotIndex = cur;
    VkVideoEncodeInfoKHR enc = {T(VIDEO_ENCODE_INFO_KHR),
                                .dstBuffer = v->output.handle,
                                .dstBufferRange = OUTPUT_SIZE,
                                .srcPictureResource = {T(VIDEO_PICTURE_RESOURCE_INFO_KHR),
                                                       .codedExtent = v->coded,
                                                       .imageViewBinding = v->src.view},
                                .pSetupReferenceSlot = &slots[cur],
                                .referenceSlotCount = n ? 1 : 0,
                                .pReferenceSlots = n ? &slots[prev] : NULL};
    vkCmdBeginQuery(cmd, v->query, 0, 0);
    if (v->is_av1)
        record_av1(v, &enc, slots);
    else
        record_h264(v, &enc, slots);
    vkCmdEndQuery(cmd, v->query, 0);
    VkVideoEndCodingInfoKHR end = {T(VIDEO_END_CODING_INFO_KHR)};
    v->CmdEndVideoCodingKHR(cmd, &end);
    VkMemoryBarrier2 b = {T(MEMORY_BARRIER_2), .srcStageMask = VK_PIPELINE_STAGE_2_VIDEO_ENCODE_BIT_KHR,
                          .srcAccessMask = VK_ACCESS_2_VIDEO_ENCODE_WRITE_BIT_KHR,
                          .dstStageMask = VK_PIPELINE_STAGE_2_HOST_BIT,
                          .dstAccessMask = VK_ACCESS_2_HOST_READ_BIT};
    VkDependencyInfo dep = {T(DEPENDENCY_INFO), .memoryBarrierCount = 1, .pMemoryBarriers = &b};
    vkCmdPipelineBarrier2(cmd, &dep);
    CHECK(vkEndCommandBuffer(cmd));
    return true;
}

bool ncu_video_encode(struct video *v, const uint8_t **header, size_t *header_len, const uint8_t **bytes,
                      size_t *len) {
    if (!record(v))
        return false;
    VkSubmitInfo compute = {T(SUBMIT_INFO), .commandBufferCount = 1, .pCommandBuffers = &v->compute.cmd,
                            .signalSemaphoreCount = 1, .pSignalSemaphores = &v->ready};
    VkPipelineStageFlags stage = VK_PIPELINE_STAGE_ALL_COMMANDS_BIT;
    VkSubmitInfo video = {T(SUBMIT_INFO),
                          .waitSemaphoreCount = 1,
                          .pWaitSemaphores = &v->ready,
                          .pWaitDstStageMask = &stage,
                          .commandBufferCount = 1,
                          .pCommandBuffers = &v->encode.cmd};
    CHECK(vkResetFences(v->dev, 1, &v->fence));
    CHECK(vkQueueSubmit(v->compute.handle, 1, &compute, VK_NULL_HANDLE));
    CHECK(vkQueueSubmit(v->encode.handle, 1, &video, v->fence));
    CHECK(vkWaitForFences(v->dev, 1, &v->fence, true, 5000000000ull));
    uint32_t result[2] = {0};
    CHECK(vkGetQueryPoolResults(v->dev, v->query, 0, 1, sizeof(result), result, sizeof(result),
                                VK_QUERY_RESULT_WITH_STATUS_BIT_KHR));
    REQUIRE(result[1] == VK_QUERY_RESULT_STATUS_COMPLETE_KHR && result[0] && result[0] <= OUTPUT_SIZE);
    *header = v->header;
    *header_len = v->frame % GOP ? 0 : v->header_size;
    *bytes = v->mapped;
    *len = result[0];
    v->frame++;
    return true;
}

void ncu_video_free(struct video *v) {
    VkDevice d = v->dev;
    if (d) {
        vkDeviceWaitIdle(d);
        vkDestroyCommandPool(d, v->compute.pool, NULL);
        vkDestroyCommandPool(d, v->encode.pool, NULL);
        vkDestroyFence(d, v->fence, NULL);
        vkDestroySemaphore(d, v->ready, NULL);
        vkDestroyPipeline(d, v->pipeline, NULL);
        vkDestroyPipelineLayout(d, v->pipeline_layout, NULL);
        vkDestroyDescriptorPool(d, v->pool, NULL);
        vkDestroyDescriptorSetLayout(d, v->layout, NULL);
        vkDestroyQueryPool(d, v->query, NULL);
        if (v->params)
            v->DestroyVideoSessionParametersKHR(d, v->params, NULL);
        if (v->session)
            v->DestroyVideoSessionKHR(d, v->session, NULL);
        for (size_t i = 0; i < COUNT(v->memory); i++)
            vkFreeMemory(d, v->memory[i], NULL);
        if (v->mapped)
            vkUnmapMemory(d, v->output.memory);
        struct buffer *buffers[] = {&v->input, &v->yuv, &v->output};
        for (size_t i = 0; i < COUNT(buffers); i++) {
            vkDestroyBuffer(d, buffers[i]->handle, NULL);
            vkFreeMemory(d, buffers[i]->memory, NULL);
        }
        struct image *images[] = {&v->src, &v->dpb};
        for (size_t i = 0; i < COUNT(images); i++) {
            vkDestroyImageView(d, images[i]->view, NULL);
            vkDestroyImage(d, images[i]->handle, NULL);
            vkFreeMemory(d, images[i]->memory, NULL);
        }
        vkDestroyDevice(d, NULL);
    }
    if (v->instance)
        vkDestroyInstance(v->instance, NULL);
    free(v);
}

struct video *ncu_video_new(uint32_t major, uint32_t minor, int fd, uint32_t width, uint32_t height,
                            uint32_t stride, bool rgba, bool inverted, bool av1, const uint32_t *shader,
                            size_t len) {
    struct video *v = calloc(1, sizeof(*v));
    if (!v)
        return NULL;
    v->geo = (struct geometry){
        .width = width, .height = height, .stride = stride / 4, .rgba = rgba, .inverted = inverted};
    v->is_av1 = av1;
    v->av1 = (VkVideoEncodeAV1ProfileInfoKHR){T(VIDEO_ENCODE_AV1_PROFILE_INFO_KHR),
                                              .stdProfile = STD_VIDEO_AV1_PROFILE_MAIN};
    v->h264 = (VkVideoEncodeH264ProfileInfoKHR){T(VIDEO_ENCODE_H264_PROFILE_INFO_KHR),
                                                .stdProfileIdc = STD_VIDEO_H264_PROFILE_IDC_BASELINE};
    v->profile =
        (VkVideoProfileInfoKHR){T(VIDEO_PROFILE_INFO_KHR),
                                .pNext = av1 ? (void *)&v->av1 : (void *)&v->h264,
                                .videoCodecOperation = av1 ? VK_VIDEO_CODEC_OPERATION_ENCODE_AV1_BIT_KHR
                                                           : VK_VIDEO_CODEC_OPERATION_ENCODE_H264_BIT_KHR,
                                .chromaSubsampling = VK_VIDEO_CHROMA_SUBSAMPLING_420_BIT_KHR,
                                .lumaBitDepth = VK_VIDEO_COMPONENT_BIT_DEPTH_8_BIT_KHR,
                                .chromaBitDepth = VK_VIDEO_COMPONENT_BIT_DEPTH_8_BIT_KHR};
    v->profiles = (VkVideoProfileListInfoKHR){T(VIDEO_PROFILE_LIST_INFO_KHR), .profileCount = 1,
                                              .pProfiles = &v->profile};
    if (open_device(v, major, minor) && session(v) &&
        buffer(v, &v->input, (VkDeviceSize)stride * height, VK_BUFFER_USAGE_STORAGE_BUFFER_BIT, fd) &&
        buffer(v, &v->yuv, (VkDeviceSize)v->geo.pitch * v->geo.rows * 3 / 2,
               VK_BUFFER_USAGE_STORAGE_BUFFER_BIT | VK_BUFFER_USAGE_TRANSFER_SRC_BIT, -1) &&
        buffer(v, &v->output, OUTPUT_SIZE, VK_BUFFER_USAGE_VIDEO_ENCODE_DST_BIT_KHR, -1) &&
        image(v, &v->src, false) && image(v, &v->dpb, true) && pipeline(v, shader, len) && convert(v))
        return v;
    ncu_video_free(v);
    return NULL;
}
