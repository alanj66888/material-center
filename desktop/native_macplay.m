#import <AppKit/AppKit.h>
#import <AVFoundation/AVFoundation.h>
#import <QuartzCore/QuartzCore.h>
#include <math.h>
#include <stdint.h>

@interface MaterialPlayback : NSObject
@property(nonatomic, strong) AVURLAsset *asset;
@property(nonatomic, strong) AVPlayerItem *item;
@property(nonatomic, strong) AVPlayer *player;
@property(nonatomic, strong) AVPlayerLayer *videoLayer;
@property(nonatomic, weak) NSView *view;
@end

@implementation MaterialPlayback
@end

static MaterialPlayback *playback(void *handle) {
    return (__bridge MaterialPlayback *)handle;
}

static int64_t milliseconds(CMTime time) {
    double seconds = CMTimeGetSeconds(time);
    return isfinite(seconds) && seconds > 0 ? (int64_t)(seconds * 1000) : 0;
}

void material_playback_resize(void *handle) {
    MaterialPlayback *state = playback(handle);
    if (state.videoLayer && state.view) {
        [CATransaction begin];
        [CATransaction setDisableActions:YES];
        state.videoLayer.frame = state.view.bounds;
        [CATransaction commit];
    }
}

void material_playback_attach(void *handle, void *surface) {
    MaterialPlayback *state = playback(handle);
    NSView *view = (__bridge NSView *)surface;
    if (!state.videoLayer || !view) {
        return;
    }
    // 换窗口时仅移动渲染层，原 AVPlayer 和 AVPlayerItem 继续解码。
    [CATransaction begin];
    [CATransaction setDisableActions:YES];
    [state.videoLayer removeFromSuperlayer];
    state.view = view;
    view.wantsLayer = YES;
    state.videoLayer.frame = view.bounds;
    [view.layer addSublayer:state.videoLayer];
    [CATransaction commit];
}

void *material_playback_open(void *surface, const char *location, int video, double volume) {
    @autoreleasepool {
        NSString *text = [NSString stringWithUTF8String:location];
        if (text.length == 0 || !surface) {
            return NULL;
        }
        BOOL progressive = [text hasPrefix:@"http://127.0.0.1:"];
        NSURL *url = progressive ? [NSURL URLWithString:text] : [NSURL fileURLWithPath:text];
        if (!url) {
            return NULL;
        }

        MaterialPlayback *state = [MaterialPlayback new];
        state.asset = [AVURLAsset URLAssetWithURL:url options:nil];
        // 由系统异步读取文件和编码信息，主线程只查询播放器状态。
        state.item = [AVPlayerItem playerItemWithAsset:state.asset];
        state.player = [AVPlayer playerWithPlayerItem:state.item];
        state.player.volume = volume;
        if (video) {
            state.videoLayer = [AVPlayerLayer playerLayerWithPlayer:state.player];
            state.videoLayer.videoGravity = AVLayerVideoGravityResizeAspect;
            material_playback_attach((__bridge void *)state, surface);
        }
        if (progressive) {
            [state.player playImmediatelyAtRate:1.0];
        } else {
            [state.player play];
        }
        return (__bridge_retained void *)state;
    }
}

void material_playback_close(void *handle) {
    @autoreleasepool {
        MaterialPlayback *state = (__bridge_transfer MaterialPlayback *)handle;
        [state.player pause];
        [state.videoLayer removeFromSuperlayer];
        [state.player replaceCurrentItemWithPlayerItem:nil];
        [state.asset cancelLoading];
    }
}

void material_playback_play(void *handle) {
    [playback(handle).player play];
}

void material_playback_pause(void *handle) {
    [playback(handle).player pause];
}

void material_playback_seek(void *handle, int64_t offset) {
    [playback(handle).player seekToTime:CMTimeMake(offset, 1000)
                         toleranceBefore:kCMTimeZero
                          toleranceAfter:kCMTimeZero];
}

int64_t material_playback_position(void *handle) {
    return milliseconds(playback(handle).player.currentTime);
}

int64_t material_playback_duration(void *handle) {
    AVPlayerItem *item = playback(handle).item;
    int64_t duration = milliseconds(item.duration);
    if (duration > 0) {
        return duration;
    }
    // 分段还在写入时，先允许在已经可读的区间内定位。
    NSValue *available = item.seekableTimeRanges.lastObject;
    return available ? milliseconds(CMTimeRangeGetEnd(available.CMTimeRangeValue)) : 0;
}

int material_playback_playing(void *handle) {
    return playback(handle).player.timeControlStatus == AVPlayerTimeControlStatusPlaying;
}

int material_playback_failed(void *handle) {
    return playback(handle).item.status == AVPlayerItemStatusFailed;
}

int material_playback_frame_ready(void *handle) {
    return playback(handle).videoLayer.readyForDisplay;
}

void material_playback_volume(void *handle, double level) {
    playback(handle).player.volume = level;
}
