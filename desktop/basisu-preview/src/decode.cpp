#include "basisu_transcoder.h"
#include <algorithm>
#include <cstdint>
#include <mutex>

extern "C" int decode_basisu_rgba(const uint8_t* data, uint32_t length,
                                 uint8_t* output, uint32_t pixels, uint32_t level) {
    if (!data || !output || !pixels || pixels > 4096u * 4096u ||
        length > 32u * 1024u * 1024u || level > 12) {
        return 0;
    }
    static std::once_flag initialized;
    std::call_once(initialized, basist::basisu_transcoder_init);

    basist::ktx2_transcoder image;
    if (!image.init(data, length) || image.get_faces() != 1 || image.get_layers() != 0 ||
        image.get_width() > 4096 || image.get_height() > 4096 || level >= image.get_levels() ||
        (!image.is_etc1s() && !image.is_uastc())) {
        return 0;
    }
    const auto width = (std::max)(image.get_width() >> level, 1u);
    const auto height = (std::max)(image.get_height() >> level, 1u);
    if (width * height != pixels || !image.start_transcoding()) {
        return 0;
    }
    return image.transcode_image_level(level, 0, 0, output, pixels,
                                      basist::transcoder_texture_format::cTFRGBA32);
}
