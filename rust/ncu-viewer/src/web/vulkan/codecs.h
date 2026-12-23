// One reference, no reordering. Quantizers are on different scales (0..255
// for AV1 and 0..51 for AVC). Reset every two seconds of active capture.
enum { AV_Q = 90, H_Q = 23, AV_IDLE_Q = 30, H_IDLE_Q = 10 };

static bool hd(const struct video *v) {
    return v->coded.width <= 1920 && v->coded.height <= 1088;
}

static StdVideoAV1Level av1_level(const struct video *v) {
    if (!hd(v))
        return STD_VIDEO_AV1_LEVEL_5_1;
    return v->fps > 30 ? STD_VIDEO_AV1_LEVEL_4_1 : STD_VIDEO_AV1_LEVEL_4_0;
}

static StdVideoH264LevelIdc h264_level(const struct video *v) {
    if (hd(v))
        return v->fps > 30 ? STD_VIDEO_H264_LEVEL_IDC_4_2 : STD_VIDEO_H264_LEVEL_IDC_4_0;
    uint32_t mbs = (v->coded.width / 16) * (v->coded.height / 16);
    if (mbs * v->fps > 2073600)
        return STD_VIDEO_H264_LEVEL_IDC_6_0;
    return mbs * v->fps > 983040 ? STD_VIDEO_H264_LEVEL_IDC_5_2 : STD_VIDEO_H264_LEVEL_IDC_5_1;
}

static bool parameters(struct video *v) {
    uint32_t w = v->coded.width, h = v->coded.height;
    StdVideoAV1ColorConfig color = {.flags.color_description_present_flag = 1,
                                    .BitDepth = 8,
                                    .subsampling_x = 1,
                                    .subsampling_y = 1,
                                    .color_primaries = STD_VIDEO_AV1_COLOR_PRIMARIES_BT_709,
                                    .transfer_characteristics = STD_VIDEO_AV1_TRANSFER_CHARACTERISTICS_BT_709,
                                    .matrix_coefficients = STD_VIDEO_AV1_MATRIX_COEFFICIENTS_BT_709};
    StdVideoAV1SequenceHeader seq = {.flags.enable_order_hint = 1,
                                     .seq_profile = STD_VIDEO_AV1_PROFILE_MAIN,
                                     .frame_width_bits_minus_1 = 15,
                                     .frame_height_bits_minus_1 = 15,
                                     .max_frame_width_minus_1 = w - 1,
                                     .max_frame_height_minus_1 = h - 1,
                                     .order_hint_bits_minus_1 = 7,
                                     .seq_force_integer_mv = STD_VIDEO_AV1_SELECT_INTEGER_MV,
                                     .seq_force_screen_content_tools =
                                         STD_VIDEO_AV1_SELECT_SCREEN_CONTENT_TOOLS,
                                     .pColorConfig = &color};
    StdVideoEncodeAV1OperatingPointInfo op = {.seq_level_idx = av1_level(v)};
    VkVideoEncodeAV1SessionParametersCreateInfoKHR av = {
        T(VIDEO_ENCODE_AV1_SESSION_PARAMETERS_CREATE_INFO_KHR), .pStdSequenceHeader = &seq,
        .stdOperatingPointCount = 1, .pStdOperatingPoints = &op};

    uint32_t right = (w - v->geo.width) / 2, bottom = (h - v->geo.height) / 2;
    // Only IDR and P pictures, in display order. Without explicit VUI limits
    // browsers can buffer several frames and drain them at every IDR.
    StdVideoH264SequenceParameterSetVui vui = {
        .flags = {.video_signal_type_present_flag = 1, .color_description_present_flag = 1,
                  .bitstream_restriction_flag = 1},
        .max_num_reorder_frames = 0,
        .max_dec_frame_buffering = 1,
        .video_format = 5,
        .colour_primaries = 1,
        .transfer_characteristics = 1,
        .matrix_coefficients = 1};
    StdVideoH264SequenceParameterSet sps = {.flags = {.constraint_set1_flag = 1,
                                                      .direct_8x8_inference_flag = 1,
                                                      .frame_mbs_only_flag = 1,
                                                      .frame_cropping_flag = right || bottom,
                                                      .vui_parameters_present_flag = 1},
                                            .profile_idc = STD_VIDEO_H264_PROFILE_IDC_BASELINE,
                                            .level_idc = h264_level(v),
                                            .chroma_format_idc = STD_VIDEO_H264_CHROMA_FORMAT_IDC_420,
                                            .pic_order_cnt_type = STD_VIDEO_H264_POC_TYPE_2,
                                            .log2_max_frame_num_minus4 = v->gop > 64 ? 3 : 2,
                                            .max_num_ref_frames = 1,
                                            .pic_width_in_mbs_minus1 = w / 16 - 1,
                                            .pic_height_in_map_units_minus1 = h / 16 - 1,
                                            .frame_crop_right_offset = right,
                                            .frame_crop_bottom_offset = bottom,
                                            .pSequenceParameterSetVui = &vui};
    StdVideoH264PictureParameterSet pps = {0};
    VkVideoEncodeH264SessionParametersAddInfoKHR add = {T(VIDEO_ENCODE_H264_SESSION_PARAMETERS_ADD_INFO_KHR),
                                                        .stdSPSCount = 1, .pStdSPSs = &sps, .stdPPSCount = 1,
                                                        .pStdPPSs = &pps};
    VkVideoEncodeH264SessionParametersCreateInfoKHR h264 = {
        T(VIDEO_ENCODE_H264_SESSION_PARAMETERS_CREATE_INFO_KHR), .maxStdSPSCount = 1, .maxStdPPSCount = 1,
        .pParametersAddInfo = &add};
    VkVideoSessionParametersCreateInfoKHR ci = {T(VIDEO_SESSION_PARAMETERS_CREATE_INFO_KHR),
                                                .pNext = v->is_av1 ? (void *)&av : (void *)&h264,
                                                .videoSession = v->session};
    CHECK(v->CreateVideoSessionParametersKHR(v->dev, &ci, NULL, &v->params));
    return true;
}

static void record_av1(struct video *v, VkVideoEncodeInfoKHR *encode, VkVideoReferenceSlotInfoKHR slots[2],
                        uint32_t q) {
    uint32_t n = v->frame % v->gop, cur = n % 2, prev = cur ^ 1;
    // Describe the single tile explicitly. Some drivers do not advertise
    // support for uniform_tile_spacing_flag even with one tile.
    uint16_t cols[] = {0, (v->coded.width + 3) / 4}, rows[] = {0, (v->coded.height + 3) / 4};
    uint16_t width = (v->coded.width - 1) / 64, height = (v->coded.height - 1) / 64;
    StdVideoAV1TileInfo tile = {.TileCols = 1, .TileRows = 1, .pMiColStarts = cols, .pMiRowStarts = rows,
                                .pWidthInSbsMinus1 = &width, .pHeightInSbsMinus1 = &height};
    StdVideoAV1Quantization quant = {.base_q_idx = q};
    StdVideoAV1LoopFilter filter = {0};
    StdVideoAV1GlobalMotion motion = {0};
    StdVideoAV1CDEF cdef = {0};
    StdVideoAV1LoopRestoration restoration = {0};
    StdVideoEncodeAV1PictureInfo pic = {.flags = {.show_frame = 1,
                                                  .showable_frame = n != 0,
                                                  .error_resilient_mode = !n,
                                                  .force_integer_mv = !n,
                                                  .is_filter_switchable = 1},
                                        .frame_type =
                                            n ? STD_VIDEO_AV1_FRAME_TYPE_INTER : STD_VIDEO_AV1_FRAME_TYPE_KEY,
                                        .order_hint = n,
                                        .primary_ref_frame = n ? 0 : STD_VIDEO_AV1_PRIMARY_REF_NONE,
                                        .refresh_frame_flags = n ? (1u << cur) : 255,
                                        .render_width_minus_1 = v->coded.width - 1,
                                        .render_height_minus_1 = v->coded.height - 1,
                                        .interpolation_filter = STD_VIDEO_AV1_INTERPOLATION_FILTER_SWITCHABLE,
                                        .TxMode = STD_VIDEO_AV1_TX_MODE_SELECT,
                                        .pTileInfo = &tile,
                                        .pQuantization = &quant,
                                        .pLoopFilter = &filter,
                                        .pGlobalMotion = &motion,
                                        .pCDEF = &cdef,
                                        .pLoopRestoration = &restoration};
    VkVideoEncodeAV1PictureInfoKHR info = {
        T(VIDEO_ENCODE_AV1_PICTURE_INFO_KHR), .pStdPictureInfo = &pic, .constantQIndex = q,
        .predictionMode = n ? VK_VIDEO_ENCODE_AV1_PREDICTION_MODE_SINGLE_REFERENCE_KHR
                            : VK_VIDEO_ENCODE_AV1_PREDICTION_MODE_INTRA_ONLY_KHR,
        .rateControlGroup = n ? VK_VIDEO_ENCODE_AV1_RATE_CONTROL_GROUP_PREDICTIVE_KHR
                              : VK_VIDEO_ENCODE_AV1_RATE_CONTROL_GROUP_INTRA_KHR};
    for (size_t i = 0; i < COUNT(info.referenceNameSlotIndices); i++) {
        info.referenceNameSlotIndices[i] = n && !i ? (int)prev : -1;
        pic.ref_frame_idx[i] = n ? prev : 0;
    }
    if (n)
        pic.ref_order_hint[prev] = n - 1;
    v->av_refs[cur] = (StdVideoEncodeAV1ReferenceInfo){.frame_type = pic.frame_type, .OrderHint = n};
    VkVideoEncodeAV1DpbSlotInfoKHR refs[2];
    for (int i = 0; i < 2; i++) {
        refs[i] = (VkVideoEncodeAV1DpbSlotInfoKHR){T(VIDEO_ENCODE_AV1_DPB_SLOT_INFO_KHR),
                                                   .pStdReferenceInfo = &v->av_refs[i]};
        slots[i].pNext = &refs[i];
    }
    encode->pNext = &info;
    v->CmdEncodeVideoKHR(v->encode_cmd, encode);
}

static void record_h264(struct video *v, VkVideoEncodeInfoKHR *encode, VkVideoReferenceSlotInfoKHR slots[2],
                        uint32_t q) {
    uint32_t n = v->frame % v->gop, cur = n % 2;
    StdVideoEncodeH264ReferenceListsInfo list = {0};
    memset(list.RefPicList0, STD_VIDEO_H264_NO_REFERENCE_PICTURE, sizeof(list.RefPicList0));
    memset(list.RefPicList1, STD_VIDEO_H264_NO_REFERENCE_PICTURE, sizeof(list.RefPicList1));
    if (n)
        list.RefPicList0[0] = cur ^ 1;
    StdVideoEncodeH264PictureInfo pic = {.flags = {.IdrPicFlag = !n, .is_reference = 1},
                                         .primary_pic_type = n ? STD_VIDEO_H264_PICTURE_TYPE_P
                                                               : STD_VIDEO_H264_PICTURE_TYPE_IDR,
                                         .frame_num = n,
                                         .PicOrderCnt = 2 * n,
                                         .pRefLists = &list};
    StdVideoEncodeH264SliceHeader slice = {.slice_type =
                                               n ? STD_VIDEO_H264_SLICE_TYPE_P : STD_VIDEO_H264_SLICE_TYPE_I};
    VkVideoEncodeH264NaluSliceInfoKHR nal = {T(VIDEO_ENCODE_H264_NALU_SLICE_INFO_KHR), .constantQp = q,
                                             .pStdSliceHeader = &slice};
    VkVideoEncodeH264PictureInfoKHR info = {T(VIDEO_ENCODE_H264_PICTURE_INFO_KHR), .naluSliceEntryCount = 1,
                                            .pNaluSliceEntries = &nal, .pStdPictureInfo = &pic};
    v->h_refs[cur] = (StdVideoEncodeH264ReferenceInfo){
        .primary_pic_type = pic.primary_pic_type, .FrameNum = n, .PicOrderCnt = 2 * n};
    VkVideoEncodeH264DpbSlotInfoKHR refs[2];
    for (int i = 0; i < 2; i++) {
        refs[i] = (VkVideoEncodeH264DpbSlotInfoKHR){T(VIDEO_ENCODE_H264_DPB_SLOT_INFO_KHR),
                                                    .pStdReferenceInfo = &v->h_refs[i]};
        slots[i].pNext = &refs[i];
    }
    encode->pNext = &info;
    v->CmdEncodeVideoKHR(v->encode_cmd, encode);
}
