/* SPDX-License-Identifier: LGPL-2.1-or-later */

#include <math.h>

#include "libavutil/common.h"
#include "libavutil/intreadwrite.h"
#include "libavutil/raw_color_params.h"

enum { RAW_PREVIEW_TRANSFER_STEPS = 4096 };

typedef struct RawPreviewFrame {
    const AVFrame *source;
    AVFrame *rgb;
    float black;
    float sensor_highlight_scale;
    float matrix[3][3];
    uint8_t transfer[RAW_PREVIEW_TRANSFER_STEPS + 1];
} RawPreviewFrame;

static int raw_preview_matrix(RawPreviewFrame *preview, const AVRawColorParams *params)
{
    // 摄影机矩阵输出 D65 XYZ，再转换成线性 Rec.709。
    static const float xyz_to_rgb[3][3] = {
        {  3.24097f, -1.53738f, -0.49861f },
        { -0.96924f,  1.87597f,  0.04156f },
        {  0.05563f, -0.20398f,  1.05697f },
    };
    const AVProResRawColorParams *camera = &params->codec.prores_raw;
    const double white = 65535. * av_q2d(params->white_level);
    const double black = 65535. * av_q2d(params->black_level);
    const double gain = av_q2d(camera->gain);
    const double balance[] = { av_q2d(camera->wb_red), 1., av_q2d(camera->wb_blue) };
    double camera_to_xyz[3][3];

    if (!isfinite(black) || !isfinite(white) || black < 0 || white > 65535 || white - black < 1 ||
        !isfinite(gain) || gain <= 0)
        return 0;
    for (int col = 0; col < 3; col++) {
        if (!isfinite(balance[col]) || balance[col] <= 0)
            return 0;
        for (int row = 0; row < 3; row++) {
            camera_to_xyz[row][col] = av_q2d(camera->color_matrix[row][col]);
            if (!isfinite(camera_to_xyz[row][col]))
                return 0;
        }
    }
    preview->black = black;
    preview->sensor_highlight_scale = 1.f / ((white - black) * 0.12f);
    for (int row = 0; row < 3; row++) {
        for (int col = 0; col < 3; col++) {
            double value = 0;
            for (int component = 0; component < 3; component++)
                value += xyz_to_rgb[row][component] * camera_to_xyz[component][col];
            value *= gain * balance[col] / (white - black);
            if (!isfinite(value) || fabs(value) > 4096)
                return 0;
            preview->matrix[row][col] = value;
        }
    }
    return 1;
}

static int raw_preview_rows(AVFilterContext *ctx, void *opaque, int job, int jobs)
{
    const RawPreviewFrame *frame = opaque;
    const AVFrame *source = frame->source;
    const AVFrame *output = frame->rgb;
    const int first = output->height * job / jobs;
    const int last = output->height * (job + 1) / jobs;
    const float knee = 0.75f;

    // 每个 RGGB 单元直接生成一个预览像素，避免先生成全尺寸 RGB。
    for (int y = first; y < last; y++) {
        const uint8_t *even = source->data[0] + (ptrdiff_t)(y * 2) * source->linesize[0];
        const uint8_t *odd = even + source->linesize[0];
        uint8_t *pixel = output->data[0] + (ptrdiff_t)y * output->linesize[0];
        for (int x = 0; x < output->width; x++, even += 4, odd += 4, pixel += 3) {
            const float red = FFMAX(0.f, AV_RL16(even) - frame->black);
            const float green = (FFMAX(0.f, AV_RL16(even + 2) - frame->black) +
                                 FFMAX(0.f, AV_RL16(odd) - frame->black)) * 0.5f;
            const float blue = FFMAX(0.f, AV_RL16(odd + 2) - frame->black);
            float rgb[3];
            for (int channel = 0; channel < 3; channel++) {
                const float *weights = frame->matrix[channel];
                rgb[channel] = weights[0] * red + weights[1] * green + weights[2] * blue;
            }
            // 传感器接近饱和或场景亮度超出 SDR 时，把亮部逐渐拉回中性。
            const float light = FFMAX(0.f, 0.2126f * rgb[0] + 0.7152f * rgb[1] + 0.0722f * rgb[2]);
            const float sensor_clip = FFMAX3(red, green, blue) * frame->sensor_highlight_scale - 0.88f / 0.12f;
            const float highlight = av_clipf(FFMAX(sensor_clip, light - 1.f), 0.f, 1.f);
            const float neutral = highlight * highlight * (3.f - 2.f * highlight);
            for (int channel = 0; channel < 3; channel++)
                rgb[channel] += (light - rgb[channel]) * neutral;
            // 整体压低超出 SDR 的亮部，保持 RGB 比值。
            const float peak = FFMAX3(rgb[0], rgb[1], rgb[2]);
            const float compression = peak <= knee ? 1.f :
                (1.f - (1.f - knee) * (1.f - knee) / (peak + 1.f - 2.f * knee)) / peak;
            for (int channel = 0; channel < 3; channel++) {
                const float display = av_clipf(rgb[channel] * compression, 0.f, 1.f);
                pixel[channel] = frame->transfer[(int)(display * RAW_PREVIEW_TRANSFER_STEPS + 0.5f)];
            }
        }
    }
    return 0;
}

static int develop_raw_preview(AVFilterContext *ctx, AVFrame **input)
{
    AVFrame *source = *input;
    RawPreviewFrame preview = { .source = source };
    const AVFrameSideData *data;
    const AVRawColorParams *params;
    int ret;

    if (source->format != AV_PIX_FMT_BAYER_RGGB16LE || source->width < 2 || source->height < 2)
        return 0;
    data = av_frame_get_side_data(source, AV_FRAME_DATA_RAW_COLOR_PARAMS);
    if (!data || data->size < sizeof(*params))
        return 0;
    params = (const AVRawColorParams *)data->data;
    if (params->type != AV_RAW_COLOR_PARAMS_PRORES_RAW || !raw_preview_matrix(&preview, params))
        return 0;

    preview.rgb = av_frame_alloc();
    if (!preview.rgb)
        return AVERROR(ENOMEM);
    ret = av_frame_copy_props(preview.rgb, source);
    if (ret < 0)
        goto error;
    preview.rgb->format = AV_PIX_FMT_RGB24;
    preview.rgb->width = source->width / 2;
    preview.rgb->height = source->height / 2;
    preview.rgb->crop_left = preview.rgb->crop_right = 0;
    preview.rgb->crop_top = preview.rgb->crop_bottom = 0;
    preview.rgb->color_range = AVCOL_RANGE_JPEG;
    preview.rgb->colorspace = AVCOL_SPC_RGB;
    preview.rgb->color_primaries = AVCOL_PRI_BT709;
    preview.rgb->color_trc = AVCOL_TRC_BT709;
    av_frame_remove_side_data(preview.rgb, AV_FRAME_DATA_RAW_COLOR_PARAMS);
    ret = av_frame_get_buffer(preview.rgb, 0);
    if (ret < 0)
        goto error;

    for (int i = 0; i <= RAW_PREVIEW_TRANSFER_STEPS; i++) {
        const float linear = (float)i / RAW_PREVIEW_TRANSFER_STEPS;
        const float coded = linear < 0.018f ? 4.5f * linear : 1.099f * powf(linear, 0.45f) - 0.099f;
        preview.transfer[i] = lrintf(coded * 255.f);
    }
    ret = ff_filter_execute(ctx, raw_preview_rows, &preview, NULL,
                            FFMIN(preview.rgb->height, ff_filter_get_nb_threads(ctx)));
    if (ret < 0)
        goto error;
    av_frame_free(input);
    *input = preview.rgb;
    return 1;

error:
    av_frame_free(&preview.rgb);
    return ret;
}
