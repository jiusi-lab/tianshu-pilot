#import <AppKit/AppKit.h>
#import <AVFoundation/AVFoundation.h>
#import <CoreMedia/CoreMedia.h>
#import <Foundation/Foundation.h>
#import <ScreenCaptureKit/ScreenCaptureKit.h>
#import <Speech/Speech.h>
#include <math.h>
#include <signal.h>
#include <sys/stat.h>
#include <unistd.h>

// Omni-UI-Pilot Native macOS System Audio Rolling Transcript Tap (`omni_sysaudio_tap.m`, v3.4.0)
// Captures macOS system playback audio (meetings, lectures, videos) via ScreenCaptureKit
// (`capturesAudio = YES`, `excludesCurrentProcessAudio = YES`, 2x2 dummy video @ 1 FPS = near-zero GPU),
// feeds 1-channel mono audio into on-device Apple ANE SFSpeechRecognizer, and appends timestamped lines
// to a 5-minute rolling JSONL ring buffer (0600, ZERO raw audio files ever persisted on disk!).

static NSString *jsonEsc(NSString *s) {
    if (!s) return @"";
    NSMutableString *m = [s mutableCopy];
    [m replaceOccurrencesOfString:@"\\" withString:@"\\\\" options:0 range:NSMakeRange(0, m.length)];
    [m replaceOccurrencesOfString:@"\"" withString:@"\\\"" options:0 range:NSMakeRange(0, m.length)];
    [m replaceOccurrencesOfString:@"\n" withString:@" " options:0 range:NSMakeRange(0, m.length)];
    [m replaceOccurrencesOfString:@"\r" withString:@"" options:0 range:NSMakeRange(0, m.length)];
    return m;
}

@interface SysAudioTranscriber : NSObject <SCStreamOutput, SCStreamDelegate>
@property (nonatomic, strong) SCStream *stream;
@property (nonatomic, strong) SFSpeechRecognizer *recognizer;
@property (nonatomic, strong) SFSpeechAudioBufferRecognitionRequest *activeReq;
@property (nonatomic, strong) SFSpeechRecognitionTask *activeTask;
@property (nonatomic, strong) dispatch_queue_t audioQueue;
@property (nonatomic, copy) NSString *outPath;
@property (nonatomic, copy) NSString *pidPath;
@property (nonatomic, copy) NSString *lastCommittedText;
@property (nonatomic, copy) NSString *latestPartialText;
@property (nonatomic, assign) CFAbsoluteTime lastVoiceTs;
@property (nonatomic, assign) CFAbsoluteTime segStartTs;
@property (nonatomic, assign) double maxMinutes;
@property (nonatomic, assign) NSInteger lineCount;
@end

@implementation SysAudioTranscriber

- (void)appendTranscriptLine:(NSString *)text {
    NSString *clean = [text stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (clean.length < 2) return;
    if ([clean isEqualToString:(self.lastCommittedText ?: @"")]) return;
    self.lastCommittedText = clean;

    NSString *dir = [self.outPath stringByDeletingLastPathComponent];
    [[NSFileManager defaultManager] createDirectoryAtPath:dir withIntermediateDirectories:YES attributes:nil error:nil];
    long long tsMs = (long long)([[NSDate date] timeIntervalSince1970] * 1000.0);
    NSString *line = [NSString stringWithFormat:@"{\"ts_ms\":%lld,\"text\":\"%@\"}\n", tsMs, jsonEsc(clean)];

    if ([[NSFileManager defaultManager] fileExistsAtPath:self.outPath]) {
        NSFileHandle *fh = [NSFileHandle fileHandleForWritingAtPath:self.outPath];
        if (fh) {
            [fh seekToEndOfFile];
            [fh writeData:[line dataUsingEncoding:NSUTF8StringEncoding]];
            [fh closeFile];
        }
    } else {
        [line writeToFile:self.outPath atomically:YES encoding:NSUTF8StringEncoding error:nil];
        chmod(self.outPath.UTF8String, 0600);
    }

    // Periodically prune rolling ring buffer to last `maxMinutes` (default 5 min, max 160 lines)
    self.lineCount += 1;
    if (self.lineCount % 12 == 0) {
        NSString *content = [NSString stringWithContentsOfFile:self.outPath encoding:NSUTF8StringEncoding error:nil];
        if (content.length > 0) {
            NSArray<NSString *> *lines = [content componentsSeparatedByCharactersInSet:[NSCharacterSet newlineCharacterSet]];
            long long cutoff = tsMs - (long long)(self.maxMinutes * 60.0 * 1000.0);
            NSMutableArray<NSString *> *kept = [NSMutableArray array];
            for (NSString *ln in lines) {
                if (ln.length < 6) continue;
                NSData *d = [ln dataUsingEncoding:NSUTF8StringEncoding];
                NSDictionary *obj = d ? [NSJSONSerialization JSONObjectWithData:d options:0 error:nil] : nil;
                if ([obj isKindOfClass:[NSDictionary class]] && [obj[@"ts_ms"] longLongValue] >= cutoff) {
                    [kept addObject:ln];
                }
            }
            if (kept.count > 160) {
                [kept removeObjectsInRange:NSMakeRange(0, kept.count - 160)];
            }
            NSString *joined = [[kept componentsJoinedByString:@"\n"] stringByAppendingString:(kept.count > 0 ? @"\n" : @"")];
            [joined writeToFile:self.outPath atomically:YES encoding:NSUTF8StringEncoding error:nil];
            chmod(self.outPath.UTF8String, 0600);
        }
    }
}

- (void)closeSegment {
    if (self.activeReq) [self.activeReq endAudio];
    SFSpeechRecognitionTask *old = self.activeTask;
    self.activeReq = nil;
    self.activeTask = nil;
    if (self.latestPartialText.length >= 2) {
        [self appendTranscriptLine:self.latestPartialText];
    }
    self.latestPartialText = @"";
    if (old) {
        [old finish];
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2500 * NSEC_PER_MSEC)), self.audioQueue, ^{
            [old cancel];
        });
    }
}

- (AVAudioPCMBuffer *)monoPCMFromSampleBuffer:(CMSampleBufferRef)sampleBuffer outRms:(float *)outRms {
    CMFormatDescriptionRef fmtDesc = CMSampleBufferGetFormatDescription(sampleBuffer);
    if (!fmtDesc) return nil;
    const AudioStreamBasicDescription *asbd = CMAudioFormatDescriptionGetStreamBasicDescription(fmtDesc);
    if (!asbd || asbd->mSampleRate <= 0) return nil;

    CMItemCount numFrames = CMSampleBufferGetNumSamples(sampleBuffer);
    if (numFrames <= 0) return nil;

    size_t ablSize = 0;
    CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(sampleBuffer, &ablSize, NULL, 0, NULL, NULL, 0, NULL);
    if (ablSize == 0) return nil;

    AudioBufferList *abl = (AudioBufferList *)malloc(ablSize);
    if (!abl) return nil;
    CMBlockBufferRef blockBuf = NULL;
    OSStatus st = CMSampleBufferGetAudioBufferListWithRetainedBlockBuffer(
        sampleBuffer, NULL, abl, ablSize, NULL, NULL,
        kCMSampleBufferFlag_AudioBufferList_Assure16ByteAlignment, &blockBuf
    );
    if (st != noErr || abl->mNumberBuffers == 0) {
        if (blockBuf) CFRelease(blockBuf);
        free(abl);
        return nil;
    }

    AVAudioFormat *monoFmt = [[AVAudioFormat alloc] initStandardFormatWithSampleRate:asbd->mSampleRate channels:1];
    AVAudioPCMBuffer *pcm = [[AVAudioPCMBuffer alloc] initWithPCMFormat:monoFmt frameCapacity:(AVAudioFrameCount)numFrames];
    if (!pcm || !pcm.floatChannelData || !pcm.floatChannelData[0]) {
        if (blockBuf) CFRelease(blockBuf);
        free(abl);
        return nil;
    }
    pcm.frameLength = (AVAudioFrameCount)numFrames;
    float *dst = pcm.floatChannelData[0];

    BOOL isFloat = (asbd->mFormatFlags & kAudioFormatFlagIsFloat) != 0;
    BOOL isNonInterleaved = (asbd->mFormatFlags & kAudioFormatFlagIsNonInterleaved) != 0;
    UInt32 chs = MAX(1u, asbd->mChannelsPerFrame);
    double sumSq = 0.0;

    if (isFloat && isNonInterleaved && abl->mBuffers[0].mData) {
        const float *src0 = (const float *)abl->mBuffers[0].mData;
        UInt32 n = MIN((UInt32)numFrames, abl->mBuffers[0].mDataByteSize / (UInt32)sizeof(float));
        for (UInt32 i = 0; i < n; i++) {
            float v = src0[i];
            dst[i] = v;
            sumSq += (double)v * v;
        }
        pcm.frameLength = n;
    } else if (isFloat && !isNonInterleaved && abl->mBuffers[0].mData) {
        const float *src = (const float *)abl->mBuffers[0].mData;
        UInt32 totalFloats = abl->mBuffers[0].mDataByteSize / (UInt32)sizeof(float);
        UInt32 n = MIN((UInt32)numFrames, totalFloats / chs);
        for (UInt32 i = 0; i < n; i++) {
            float v = src[i * chs];
            dst[i] = v;
            sumSq += (double)v * v;
        }
        pcm.frameLength = n;
    } else if (!isFloat && abl->mBuffers[0].mData && asbd->mBitsPerChannel == 16) {
        const int16_t *src = (const int16_t *)abl->mBuffers[0].mData;
        UInt32 step = isNonInterleaved ? 1 : chs;
        UInt32 n = MIN((UInt32)numFrames, (abl->mBuffers[0].mDataByteSize / 2u) / step);
        for (UInt32 i = 0; i < n; i++) {
            float v = (float)src[i * step] / 32768.0f;
            dst[i] = v;
            sumSq += (double)v * v;
        }
        pcm.frameLength = n;
    } else {
        pcm.frameLength = 0;
    }

    if (blockBuf) CFRelease(blockBuf);
    free(abl);
    if (outRms) {
        *outRms = (pcm.frameLength > 0) ? (float)sqrt(sumSq / (double)pcm.frameLength) : 0.0f;
    }
    return (pcm.frameLength > 0) ? pcm : nil;
}

- (void)stream:(SCStream *)stream didOutputSampleBuffer:(CMSampleBufferRef)sampleBuffer ofType:(SCStreamOutputType)type {
    (void)stream;
    if (type != SCStreamOutputTypeAudio) return;
    float rms = 0.0f;
    AVAudioPCMBuffer *mono = [self monoPCMFromSampleBuffer:sampleBuffer outRms:&rms];
    if (!mono) return;

    CFAbsoluteTime now = CFAbsoluteTimeGetCurrent();
    if (!self.activeReq) {
        if (rms >= 0.0045f) {
            self.lastVoiceTs = now;
            self.segStartTs = now;
            self.latestPartialText = @"";
            SFSpeechAudioBufferRecognitionRequest *req = [[SFSpeechAudioBufferRecognitionRequest alloc] init];
            req.shouldReportPartialResults = YES;
            req.taskHint = SFSpeechRecognitionTaskHintDictation;
            if (self.recognizer.supportsOnDeviceRecognition) {
                req.requiresOnDeviceRecognition = YES;
            }
            [req appendAudioPCMBuffer:mono];
            self.activeReq = req;
            __weak typeof(self) weakSelf = self;
            self.activeTask = [self.recognizer recognitionTaskWithRequest:req resultHandler:^(SFSpeechRecognitionResult *result, NSError *error) {
                __strong typeof(self) strongSelf = weakSelf;
                if (!strongSelf) return;
                dispatch_async(strongSelf.audioQueue, ^{
                    if (result) {
                        NSString *t = result.bestTranscription.formattedString ?: @"";
                        if (t.length > 0) strongSelf.latestPartialText = t;
                        if (result.isFinal) {
                            [strongSelf appendTranscriptLine:t];
                            strongSelf.latestPartialText = @"";
                            strongSelf.activeReq = nil;
                            strongSelf.activeTask = nil;
                        }
                    } else if (error) {
                        [strongSelf closeSegment];
                    }
                });
            }];
        }
    } else {
        [self.activeReq appendAudioPCMBuffer:mono];
        if (rms >= 0.0032f) self.lastVoiceTs = now;
        if ((now - self.lastVoiceTs) >= 1.1 || (now - self.segStartTs) >= 18.0) {
            [self closeSegment];
        }
    }
}

@end

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSString *outPath = [NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot/sys_audio_transcript.jsonl"];
        NSString *pidPath = [NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot/sys_audio.pid"];
        NSString *localeId = @"zh-CN";
        double maxMinutes = 5.0;

        for (int i = 1; i < argc; i++) {
            NSString *a = [NSString stringWithUTF8String:argv[i]];
            if ([a isEqualToString:@"--out-file"] && i + 1 < argc) outPath = [NSString stringWithUTF8String:argv[++i]];
            else if ([a isEqualToString:@"--pid-file"] && i + 1 < argc) pidPath = [NSString stringWithUTF8String:argv[++i]];
            else if ([a isEqualToString:@"--locale"] && i + 1 < argc) localeId = [NSString stringWithUTF8String:argv[++i]];
            else if ([a isEqualToString:@"--max-minutes"] && i + 1 < argc) maxMinutes = atof(argv[++i]);
        }

        if (@available(macOS 13.0, *)) {
            [NSApplication sharedApplication];
            [NSApp setActivationPolicy:NSApplicationActivationPolicyProhibited];

            SysAudioTranscriber *trans = [[SysAudioTranscriber alloc] init];
            trans.outPath = outPath;
            trans.pidPath = pidPath;
            trans.maxMinutes = (maxMinutes > 0.5) ? maxMinutes : 5.0;
            trans.audioQueue = dispatch_queue_create("com.omni.ui.pilot.sysaudio", DISPATCH_QUEUE_SERIAL);
            trans.recognizer = [[SFSpeechRecognizer alloc] initWithLocale:[NSLocale localeWithLocaleIdentifier:localeId]];

            if (!trans.recognizer || !trans.recognizer.isAvailable) {
                fprintf(stderr, "SYS_AUDIO_SPEECH_UNAVAILABLE\n");
                return 2;
            }

            void (^cleanupPid)(void) = ^{
                if (pidPath.length > 0) [[NSFileManager defaultManager] removeItemAtPath:pidPath error:nil];
            };
            signal(SIGTERM, SIG_IGN);
            signal(SIGINT, SIG_IGN);
            dispatch_source_t sigT = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGTERM, 0, dispatch_get_main_queue());
            dispatch_source_t sigI = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGINT, 0, dispatch_get_main_queue());
            dispatch_source_set_event_handler(sigT, ^{ cleanupPid(); exit(0); });
            dispatch_source_set_event_handler(sigI, ^{ cleanupPid(); exit(0); });
            dispatch_resume(sigT);
            dispatch_resume(sigI);

            [SCShareableContent getShareableContentWithCompletionHandler:^(SCShareableContent *content, NSError *err) {
                if (err || !content || content.displays.count == 0) {
                    fprintf(stderr, "SYS_AUDIO_CAPTURE_DENIED:%s\n", err ? err.localizedDescription.UTF8String : "no_display");
                    fflush(stderr);
                    cleanupPid();
                    exit(3);
                }
                SCDisplay *disp = content.displays.firstObject;
                SCContentFilter *filter = [[SCContentFilter alloc] initWithDisplay:disp excludingWindows:@[]];
                SCStreamConfiguration *cfg = [[SCStreamConfiguration alloc] init];
                cfg.capturesAudio = YES;
                cfg.excludesCurrentProcessAudio = YES;
                cfg.channelCount = 1;
                cfg.sampleRate = 16000;
                // Minimal 2x2 @ 1fps dummy video so ScreenCaptureKit spends ~0% GPU on video frames!
                cfg.width = 2;
                cfg.height = 2;
                cfg.minimumFrameInterval = CMTimeMake(1, 1);

                SCStream *stream = [[SCStream alloc] initWithFilter:filter configuration:cfg delegate:trans];
                NSError *outErr = nil;
                [stream addStreamOutput:trans type:SCStreamOutputTypeAudio sampleHandlerQueue:trans.audioQueue error:&outErr];
                if (outErr) {
                    fprintf(stderr, "SYS_AUDIO_OUTPUT_ERR:%s\n", outErr.localizedDescription.UTF8String);
                    fflush(stderr);
                    cleanupPid();
                    exit(4);
                }
                trans.stream = stream;
                [stream startCaptureWithCompletionHandler:^(NSError *startErr) {
                    if (startErr) {
                        fprintf(stderr, "SYS_AUDIO_START_ERR:%s\n", startErr.localizedDescription.UTF8String);
                        fflush(stderr);
                        cleanupPid();
                        exit(5);
                    }
                    if (pidPath.length > 0) {
                        [[NSString stringWithFormat:@"%d", getpid()] writeToFile:pidPath atomically:YES encoding:NSUTF8StringEncoding error:nil];
                    }
                    fprintf(stderr, "SYS_AUDIO_TAP_READY pid=%d locale=%s on_device_ane=%s rolling_min=%.1f\n",
                            getpid(), localeId.UTF8String, trans.recognizer.supportsOnDeviceRecognition ? "true" : "false", trans.maxMinutes);
                    fflush(stderr);
                }];
            }];

            [[NSRunLoop mainRunLoop] run];
        } else {
            fprintf(stderr, "SYS_AUDIO_REQUIRES_MACOS_13\n");
            return 2;
        }
    }
    return 0;
}
