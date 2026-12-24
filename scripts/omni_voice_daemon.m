#import <AppKit/AppKit.h>
#import <AVFoundation/AVFoundation.h>
#import <Foundation/Foundation.h>
#import <Speech/Speech.h>
#include <math.h>
#include <signal.h>
#include <sys/stat.h>
#include <unistd.h>

// Omni-UI-Pilot Native Apple Silicon Full-Duplex Voice Wake & Barge-In Daemon (Objective-C ARC, ~65 KB binary, <15 MB RSS)
//
// Architectural safeguards:
//   1. 0.45s PCM Pre-Roll Ring Buffer (18 deep-copied buffers) + RMS Energy VAD Gate: `SFSpeechRecognitionTask`
//      is opened ONLY during active speech bursts and finalized gracefully (`finish`, never premature 450ms cancel).
//   2. Non-blocking RunLoop TCC Auth + Strict Fail-Closed: never writes PID / pretends READY when Speech or Mic
//      authorization status != Authorized (prevents silent auth_status=0 zombie daemon!).
//   3. Dual-State Full-Duplex Routing + Real-Time Live Caption JSON (`--live-file`):
//      - Standby (`omni_active_run.lock` absent): detects wake words ("领航员"/"Omni"/"欧米"/"小智"/"副驾"/"hey omni"...)
//        and emits auto-execute JSONL to `wake_queue.jsonl`; non-wake utterances still update `voice_live.json`
//        so OmniPilot.app displays real-time captions & fills `#goalInput` for 1-key confirmation.
//      - Active Execution (`omni_active_run.lock` present): wake-free full-duplex barge-in! Fast-path
//        stop/pause/teach triggers fire immediately on partial transcripts (<50ms), while redirect goals
//        fire on utterance completion into `steer.jsonl`.
//   4. Echo Self-Trigger Suppression: mutes VAD & recognition during `AVSpeechSynthesizer` short acks + 380ms tail.
//   5. 30-Minute Idle Auto-Sleep (`--idle-timeout-sec 1800`) + PID lifecycle cleanup.

static NSString *jsonEscape(NSString *s) {
    if (!s) return @"";
    NSMutableString *m = [s mutableCopy];
    [m replaceOccurrencesOfString:@"\\" withString:@"\\\\" options:0 range:NSMakeRange(0, m.length)];
    [m replaceOccurrencesOfString:@"\"" withString:@"\\\"" options:0 range:NSMakeRange(0, m.length)];
    [m replaceOccurrencesOfString:@"\n" withString:@"\\n" options:0 range:NSMakeRange(0, m.length)];
    [m replaceOccurrencesOfString:@"\r" withString:@"\\r" options:0 range:NSMakeRange(0, m.length)];
    [m replaceOccurrencesOfString:@"\t" withString:@"\\t" options:0 range:NSMakeRange(0, m.length)];
    return m;
}

static void appendJsonLine(NSString *path, NSString *line) {
    if (!path || path.length == 0 || !line) return;
    NSString *dir = [path stringByDeletingLastPathComponent];
    [[NSFileManager defaultManager] createDirectoryAtPath:dir withIntermediateDirectories:YES attributes:nil error:nil];
    NSData *data = [[line stringByAppendingString:@"\n"] dataUsingEncoding:NSUTF8StringEncoding];
    if ([[NSFileManager defaultManager] fileExistsAtPath:path]) {
        NSFileHandle *fh = [NSFileHandle fileHandleForWritingAtPath:path];
        if (fh) {
            [fh seekToEndOfFile];
            [fh writeData:data];
            [fh closeFile];
        }
    } else {
        [data writeToFile:path atomically:YES];
    }
}

static void appendPCMTo16kRing(AVAudioPCMBuffer *buf, NSMutableData *pcm16k) {
    if (!buf || !pcm16k || buf.frameLength == 0 || !buf.floatChannelData) return;
    const float *ch0 = buf.floatChannelData[0];
    if (!ch0) return;
    double srcRate = buf.format.sampleRate;
    if (srcRate <= 0.0) srcRate = 16000.0;
    NSUInteger srcLen = (NSUInteger)buf.frameLength;
    double ratio = srcRate / 16000.0;
    NSUInteger outLen = (NSUInteger)fmax(1.0, floor((double)srcLen / ratio));
    int16_t stackTmp[1024];
    int16_t *dst = (outLen <= 1024) ? stackTmp : (int16_t *)malloc(outLen * sizeof(int16_t));
    if (!dst) return;
    for (NSUInteger i = 0; i < outLen; i++) {
        double srcPos = (double)i * ratio;
        NSUInteger idx = (NSUInteger)srcPos;
        if (idx >= srcLen) idx = srcLen - 1;
        NSUInteger idx2 = (idx + 1 < srcLen) ? (idx + 1) : idx;
        double frac = srcPos - (double)idx;
        float s = (float)((1.0 - frac) * ch0[idx] + frac * ch0[idx2]);
        if (s > 1.0f) s = 1.0f;
        else if (s < -1.0f) s = -1.0f;
        dst[i] = (int16_t)lrintf(s * 32767.0f);
    }
    [pcm16k appendBytes:dst length:(outLen * sizeof(int16_t))];
    if (dst != stackTmp) free(dst);
    const NSUInteger maxBytes = 16000 * 12 * sizeof(int16_t);
    if (pcm16k.length > maxBytes) {
        [pcm16k replaceBytesInRange:NSMakeRange(0, pcm16k.length - maxBytes) withBytes:NULL length:0];
    }
}

static BOOL writeWav16kAtomically(NSString *wavPath, NSData *pcm16k) {
    if (!wavPath || wavPath.length == 0 || !pcm16k) return NO;
    if (pcm16k.length < (NSUInteger)(16000 * 0.30 * 2)) return NO;
    uint32_t dataBytes = (uint32_t)pcm16k.length;
    uint32_t riffSize = 36 + dataBytes;
    uint32_t sampleRate = 16000;
    uint32_t byteRate = sampleRate * 2;
    uint16_t audioFmt = 1, numCh = 1, blockAlign = 2, bitsPerSample = 16;
    uint32_t fmtSize = 16;

    unsigned char hdr[44];
    memcpy(hdr + 0, "RIFF", 4);
    memcpy(hdr + 4, &riffSize, 4);
    memcpy(hdr + 8, "WAVE", 4);
    memcpy(hdr + 12, "fmt ", 4);
    memcpy(hdr + 16, &fmtSize, 4);
    memcpy(hdr + 20, &audioFmt, 2);
    memcpy(hdr + 22, &numCh, 2);
    memcpy(hdr + 24, &sampleRate, 4);
    memcpy(hdr + 28, &byteRate, 4);
    memcpy(hdr + 32, &blockAlign, 2);
    memcpy(hdr + 34, &bitsPerSample, 2);
    memcpy(hdr + 36, "data", 4);
    memcpy(hdr + 40, &dataBytes, 4);

    NSMutableData *wav = [NSMutableData dataWithCapacity:(44 + pcm16k.length)];
    [wav appendBytes:hdr length:44];
    [wav appendData:pcm16k];

    NSString *tmpPath = [wavPath stringByAppendingString:@".tmp"];
    if (![wav writeToFile:tmpPath atomically:NO]) return NO;
    chmod(tmpPath.UTF8String, 0600);
    if (rename(tmpPath.UTF8String, wavPath.UTF8String) != 0) {
        unlink(tmpPath.UTF8String);
        return NO;
    }
    return YES;
}

static void writeLiveStatusEx(
    NSString *liveFile,
    NSString *state,
    NSString *text,
    BOOL isFinal,
    BOOL wakeMatched,
    NSString *goal,
    float rms,
    long long seq,
    NSString *clipPath,
    float noiseFloor,
    BOOL isPtt,
    BOOL vpEnabled
) {
    if (!liveFile || liveFile.length == 0) return;
    NSString *dir = [liveFile stringByDeletingLastPathComponent];
    [[NSFileManager defaultManager] createDirectoryAtPath:dir withIntermediateDirectories:YES attributes:nil error:nil];
    long long tsMs = (long long)([[NSDate date] timeIntervalSince1970] * 1000.0);
    NSString *payload = [NSString stringWithFormat:
        @"{\"seq\":%lld,\"state\":\"%@\",\"text\":\"%@\",\"is_final\":%s,\"wake_matched\":%s,\"goal\":\"%@\",\"rms\":%.4f,\"noise_floor\":%.4f,\"ptt\":%s,\"voice_processing\":%s,\"clip_path\":\"%@\",\"ts_ms\":%lld}\n",
        seq,
        jsonEscape(state),
        jsonEscape(text ?: @""),
        isFinal ? "true" : "false",
        wakeMatched ? "true" : "false",
        jsonEscape(goal ?: @""),
        rms,
        noiseFloor,
        isPtt ? "true" : "false",
        vpEnabled ? "true" : "false",
        jsonEscape(clipPath ?: @""),
        tsMs];
    [payload writeToFile:liveFile atomically:YES encoding:NSUTF8StringEncoding error:nil];
}

static void writeLiveStatus(
    NSString *liveFile,
    NSString *state,
    NSString *text,
    BOOL isFinal,
    BOOL wakeMatched,
    NSString *goal,
    float rms,
    long long seq
) {
    writeLiveStatusEx(liveFile, state, text, isFinal, wakeMatched, goal, rms, seq, @"", 0.004f, NO, NO);
}

static AVAudioPCMBuffer *cloneMonoPCMBuffer(AVAudioPCMBuffer *src, AVAudioFormat *monoFmt) {
    if (!src || src.frameLength == 0 || !src.floatChannelData || !src.floatChannelData[0]) return nil;
    AVAudioFormat *fmt = monoFmt ?: [[AVAudioFormat alloc] initStandardFormatWithSampleRate:src.format.sampleRate channels:1];
    if (!fmt) return nil;
    AVAudioPCMBuffer *dst = [[AVAudioPCMBuffer alloc] initWithPCMFormat:fmt frameCapacity:src.frameLength];
    if (!dst || !dst.floatChannelData || !dst.floatChannelData[0]) return nil;
    dst.frameLength = src.frameLength;
    memcpy(dst.floatChannelData[0], src.floatChannelData[0], (size_t)src.frameLength * sizeof(float));
    return dst;
}

static float computeBufferRMS(AVAudioPCMBuffer *buffer) {
    float * const *chan = buffer.floatChannelData;
    if (!chan || !chan[0] || buffer.frameLength == 0) return 0.0f;
    AVAudioFrameCount n = buffer.frameLength;
    const float *ptr = chan[0];
    double sumSq = 0.0;
    for (AVAudioFrameCount i = 0; i < n; i++) {
        double v = ptr[i];
        sumSq += v * v;
    }
    return (float)sqrt(sumSq / (double)n);
}

static void classifyBargeIn(NSString *raw, NSString **outCmd, NSString **outGoal, BOOL *outFastPath) {
    NSString *txt = [raw stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    NSString *low = [txt lowercaseString];
    NSArray<NSString *> *abortKeys = @[@"停止", @"停下", @"别动", @"急停", @"取消执行", @"abort", @"stop now"];
    for (NSString *k in abortKeys) {
        if ([low containsString:k]) { *outCmd = @"abort"; *outGoal = @""; *outFastPath = YES; return; }
    }
    NSArray<NSString *> *pauseKeys = @[@"暂停", @"停一下", @"等一下", @"先等等", @"pause", @"hold on"];
    for (NSString *k in pauseKeys) {
        if ([low containsString:k]) { *outCmd = @"pause"; *outGoal = @""; *outFastPath = YES; return; }
    }
    NSArray<NSString *> *teachKeys = @[@"只圈出", @"圈出来", @"教我点", @"别替我点", @"教学模式", @"teach"];
    for (NSString *k in teachKeys) {
        if ([low containsString:k]) { *outCmd = @"teach_only"; *outGoal = txt; *outFastPath = YES; return; }
    }
    // Open-office anti-chatter guard: NEVER treat ambient colleague speech ("进展邮件有吗", "是什么时候") as redirect!
    // Require either a wake word OR an explicit redirect cue ("改成/换成/改去/不对，...").
    NSArray<NSString *> *redirectCues = @[
        @"天枢", @"天书", @"天舒", @"tianshu",
        @"贾维斯", @"家维斯", @"加维斯", @"假维斯", @"甲维斯", @"小贾", @"jarvis",
        @"领航员", @"omni", @"欧米", @"奥米", @"小智", @"副驾",
        @"改成", @"换成", @"改去", @"转去", @"不对，", @"不对,", @"不是这个，",
        @"instead", @"switch to", @"change to"
    ];
    BOOL explicitRedirect = NO;
    for (NSString *rc in redirectCues) {
        if ([low containsString:rc]) { explicitRedirect = YES; break; }
    }
    if (!explicitRedirect) {
        *outCmd = nil;
        *outGoal = @"";
        *outFastPath = NO;
        return;
    }
    *outCmd = @"redirect";
    *outGoal = txt;
    *outFastPath = NO;
}

static BOOL isSafeAffirmativePartialGoal(NSString *goal) {
    if (!goal || goal.length < 4) return NO;
    NSString *low = [goal lowercaseString];
    // Jev Round-1 Guardrail: block negation/hesitation prefixes so "不要打开设置，去打开场景库" never acts early on "设置"
    NSArray<NSString *> *negKeys = @[@"不要", @"别", @"先别", @"不是", @"不用", @"取消", @"算了", @"等下", @"等等", @"不对", @"如果", @"还是", @"don't", @"do not", @"not ", @"wait", @"cancel", @"instead"];
    for (NSString *nk in negKeys) {
        if ([low containsString:nk]) return NO;
    }
    // Hard block mutating/destructive verbs on partial transcripts
    NSArray<NSString *> *mutKeys = @[@"删除", @"清空", @"移除", @"发送", @"群发", @"提交", @"保存", @"修改", @"支付", @"格式化", @"重启", @"delete", @"remove", @"send", @"submit", @"pay", @"format", @"rm "];
    for (NSString *mk in mutKeys) {
        if ([low containsString:mk]) return NO;
    }
    NSArray<NSString *> *navVerbs = @[@"打开", @"进入", @"跳转", @"切换", @"搜索", @"查看", @"查询", @"看看", @"open ", @"go to ", @"search ", @"show "];
    for (NSString *nv in navVerbs) {
        if ([low containsString:nv]) return YES;
    }
    return NO;
}

static NSString *routeTranscript(
    NSString *text,
    BOOL isFinal,
    NSString *steerFile,
    NSString *wakeFile,
    NSString *activeLockFile,
    BOOL *emittedLock,
    BOOL *emittedPartialLock,
    NSString **outMatchedGoal
) {
    NSString *cleaned = [text stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (cleaned.length == 0 || *emittedLock) return nil;

    BOOL isActiveRun = (activeLockFile.length > 0 && [[NSFileManager defaultManager] fileExistsAtPath:activeLockFile]);
    long long tsMs = (long long)([[NSDate date] timeIntervalSince1970] * 1000.0);

    if (isActiveRun) {
        NSString *cmd = nil, *goal = nil;
        BOOL fast = NO;
        classifyBargeIn(cleaned, &cmd, &goal, &fast);
        if (!cmd || cmd.length == 0) {
            return @"ignored_ambient_speech";
        }
        if (fast || isFinal) {
            *emittedLock = YES;
            if (outMatchedGoal) *outMatchedGoal = goal ?: cleaned;
            NSString *json = [NSString stringWithFormat:
                @"{\"command\":\"%@\",\"new_goal\":\"%@\",\"text\":\"%@\",\"source\":\"voice_full_duplex\",\"ts_ms\":%lld}",
                cmd, jsonEscape(goal), jsonEscape(cleaned), tsMs];
            appendJsonLine(steerFile, json);
            return cmd;
        }
        return nil;
    } else {
        NSString *low = [cleaned lowercaseString];
        // Prefix-only wake words (must appear within first 4 chars so mid-sentence words like "发一个Omni真好用" NEVER chop the sentence!)
        NSArray<NSString *> *wakeWords = @[
            @"你好天枢", @"嗨天枢", @"嘿天枢", @"hey tianshu", @"tianshu",
            @"天枢星", @"天枢", @"你好天数", @"你好天书", @"天数", @"天书", @"天舒", @"天树", @"天叔", @"天输", @"添书", @"听书", @"田叔",
            @"你好贾维斯", @"嗨贾维斯", @"嘿贾维斯", @"hey jarvis", @"jarvis",
            @"贾维斯", @"家维斯", @"加维斯", @"假维斯", @"甲维斯", @"佳维斯", @"嘉维斯", @"小贾",
            @"你好领航员", @"hey omni", @"领航员", @"李航员", @"林航员", @"李浩源",
            @"omni", @"欧米", @"奥米", @"欧尼", @"小欧", @"小智", @"副驾"
        ];
        NSString *bestWord = nil;
        NSRange bestRange = NSMakeRange(NSNotFound, 0);
        for (NSString *w in wakeWords) {
            NSRange r = [low rangeOfString:w];
            if (r.location != NSNotFound && r.location <= 4) {
                if (bestRange.location == NSNotFound ||
                    r.location < bestRange.location ||
                    (r.location == bestRange.location && r.length > bestRange.length)) {
                    bestRange = r;
                    bestWord = w;
                }
            }
        }
        if (bestWord && bestRange.location != NSNotFound) {
            NSUInteger afterIdx = bestRange.location + bestRange.length;
            NSString *goalPart = (afterIdx < cleaned.length) ? [cleaned substringFromIndex:afterIdx] : @"";
            NSCharacterSet *trimSet = [NSCharacterSet characterSetWithCharactersInString:@" ，,。:：!！?？\t\n"];
            goalPart = [goalPart stringByTrimmingCharactersInSet:trimSet];
            if (!isFinal) {
                if (emittedPartialLock && !(*emittedPartialLock) && isSafeAffirmativePartialGoal(goalPart)) {
                    *emittedPartialLock = YES;
                    if (outMatchedGoal) *outMatchedGoal = goalPart;
                    NSString *pJson = [NSString stringWithFormat:
                        @"{\"event\":\"partial_wake\",\"wake_word\":\"%@\",\"goal\":\"%@\",\"raw_text\":\"%@\",\"speculative\":true,\"ts_ms\":%lld}",
                        jsonEscape(bestWord), jsonEscape(goalPart), jsonEscape(cleaned), tsMs];
                    appendJsonLine(wakeFile, pJson);
                    return @"partial_wake";
                }
                return nil;
            }
            // Require meaningful goal (>= 2 chars) after prefix wake word; bare wake word alone shouldn't trigger random action
            if (goalPart.length < 2) {
                return nil;
            }
            *emittedLock = YES;
            if (outMatchedGoal) *outMatchedGoal = goalPart;
            NSString *json = [NSString stringWithFormat:
                @"{\"event\":\"wake\",\"wake_word\":\"%@\",\"goal\":\"%@\",\"raw_text\":\"%@\",\"ts_ms\":%lld}",
                jsonEscape(bestWord), jsonEscape(goalPart), jsonEscape(cleaned), tsMs];
            appendJsonLine(wakeFile, json);
            return @"wake";
        }
        return nil;
    }
}

@interface EchoSafeSpeaker : NSObject <AVSpeechSynthesizerDelegate>
@property (nonatomic, strong) AVSpeechSynthesizer *synth;
@property (nonatomic, assign) CFAbsoluteTime muteUntil;
- (void)speakShortAck:(NSString *)phrase;
@end

@implementation EchoSafeSpeaker
- (instancetype)init {
    if ((self = [super init])) {
        _synth = [[AVSpeechSynthesizer alloc] init];
        _synth.delegate = self;
        _muteUntil = 0.0;
    }
    return self;
}
- (void)speakShortAck:(NSString *)phrase {
    if (!phrase || phrase.length == 0) return;
    self.muteUntil = CFAbsoluteTimeGetCurrent() + 1.8;
    AVSpeechUtterance *utt = [AVSpeechUtterance speechUtteranceWithString:phrase];
    utt.voice = [AVSpeechSynthesisVoice voiceWithLanguage:@"zh-CN"];
    utt.rate = 0.54f;
    utt.volume = 0.75f;
    [self.synth speakUtterance:utt];
}
- (void)speechSynthesizer:(AVSpeechSynthesizer *)synthesizer didFinishSpeechUtterance:(AVSpeechUtterance *)utterance {
    self.muteUntil = CFAbsoluteTimeGetCurrent() + 0.38;
}
@end

int main(int argc, const char * argv[]) {
    @autoreleasepool {
        NSString *mode = @"daemon";
        NSString *steerFile = @"";
        NSString *wakeFile = @"";
        NSString *liveFile = @"";
        NSString *activeLockFile = @"";
        NSString *pidFile = @"";
        NSString *clipFile = [NSString stringWithFormat:@"/tmp/omni-voice-latest-%d.wav", (int)getuid()];
        NSString *pttLockFile = [NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot/ptt_active.lock"];
        NSString *audioFile = @"";
        NSString *inputText = @"";
        NSString *localeId = @"zh-CN";
        float vadThreshold = 0.006f;
        double idleTimeoutSec = 1800.0;
        BOOL ttsAck = NO;

        for (int i = 1; i < argc; i++) {
            NSString *a = [NSString stringWithUTF8String:argv[i]];
            if ([a isEqualToString:@"--daemon"]) mode = @"daemon";
            else if ([a isEqualToString:@"--check-env"]) mode = @"check-env";
            else if ([a isEqualToString:@"--process-text"] && i + 1 < argc) { mode = @"process-text"; inputText = [NSString stringWithUTF8String:argv[++i]]; }
            else if ([a isEqualToString:@"--process-partial-text"] && i + 1 < argc) { mode = @"process-partial-text"; inputText = [NSString stringWithUTF8String:argv[++i]]; }
            else if ([a isEqualToString:@"--transcribe-file"] && i + 1 < argc) { mode = @"transcribe-file"; audioFile = [NSString stringWithUTF8String:argv[++i]]; }
            else if ([a isEqualToString:@"--steer-file"] && i + 1 < argc) steerFile = [NSString stringWithUTF8String:argv[++i]];
            else if ([a isEqualToString:@"--wake-file"] && i + 1 < argc) wakeFile = [NSString stringWithUTF8String:argv[++i]];
            else if ([a isEqualToString:@"--live-file"] && i + 1 < argc) liveFile = [NSString stringWithUTF8String:argv[++i]];
            else if ([a isEqualToString:@"--active-lock"] && i + 1 < argc) activeLockFile = [NSString stringWithUTF8String:argv[++i]];
            else if ([a isEqualToString:@"--pid-file"] && i + 1 < argc) pidFile = [NSString stringWithUTF8String:argv[++i]];
            else if ([a isEqualToString:@"--clip-file"] && i + 1 < argc) clipFile = [NSString stringWithUTF8String:argv[++i]];
            else if ([a isEqualToString:@"--ptt-lock"] && i + 1 < argc) pttLockFile = [NSString stringWithUTF8String:argv[++i]];
            else if ([a isEqualToString:@"--vad-threshold"] && i + 1 < argc) vadThreshold = (float)atof(argv[++i]);
            else if ([a isEqualToString:@"--idle-timeout-sec"] && i + 1 < argc) idleTimeoutSec = atof(argv[++i]);
            else if ([a isEqualToString:@"--tts-ack"]) ttsAck = YES;
        }

        if ([mode isEqualToString:@"check-env"]) {
            SFSpeechRecognizer *rec = [[SFSpeechRecognizer alloc] initWithLocale:[NSLocale localeWithLocaleIdentifier:localeId]];
            BOOL avail = rec ? rec.isAvailable : NO;
            BOOL onDev = rec ? rec.supportsOnDeviceRecognition : NO;
            NSInteger auth = (NSInteger)[SFSpeechRecognizer authorizationStatus];
            NSInteger micAuth = (NSInteger)[AVCaptureDevice authorizationStatusForMediaType:AVMediaTypeAudio];
            printf("{\"ok\":true,\"locale\":\"%s\",\"recognizer_available\":%s,\"supports_on_device_ane\":%s,\"auth_status_code\":%ld,\"mic_status_code\":%ld}\n",
                   localeId.UTF8String, avail ? "true" : "false", onDev ? "true" : "false", (long)auth, (long)micAuth);
            return 0;
        }

        if ([mode isEqualToString:@"process-text"] || [mode isEqualToString:@"process-partial-text"]) {
            BOOL lock = NO, pLock = NO;
            BOOL isFin = [mode isEqualToString:@"process-text"];
            NSString *matchedGoal = nil;
            NSString *res = routeTranscript(inputText, isFin, steerFile, wakeFile, activeLockFile, &lock, &pLock, &matchedGoal);
            NSString *tag = res ? res : @"ignored_no_wake_word";
            printf("{\"ok\":true,\"routed_action\":\"%s\",\"goal\":\"%s\",\"is_final\":%s}\n",
                   jsonEscape(tag).UTF8String, jsonEscape(matchedGoal ?: @"").UTF8String, isFin ? "true" : "false");
            return 0;
        }

        if ([mode isEqualToString:@"transcribe-file"]) {
            if (![[NSFileManager defaultManager] fileExistsAtPath:audioFile]) {
                printf("{\"ok\":false,\"error\":\"audio_file_not_found\"}\n");
                return 2;
            }
            SFSpeechRecognizer *rec = [[SFSpeechRecognizer alloc] initWithLocale:[NSLocale localeWithLocaleIdentifier:localeId]];
            if (!rec || !rec.isAvailable) {
                printf("{\"ok\":false,\"error\":\"ENV_SPEECH_RECOGNIZER_UNAVAILABLE\"}\n");
                return 2;
            }
            SFSpeechURLRecognitionRequest *req = [[SFSpeechURLRecognitionRequest alloc] initWithURL:[NSURL fileURLWithPath:audioFile]];
            if (rec.supportsOnDeviceRecognition) req.requiresOnDeviceRecognition = YES;
            dispatch_semaphore_t sem = dispatch_semaphore_create(0);
            __block NSString *bestText = @"";
            __block NSString *errMsg = @"";
            [rec recognitionTaskWithRequest:req resultHandler:^(SFSpeechRecognitionResult *result, NSError *error) {
                if (result) {
                    bestText = result.bestTranscription.formattedString ?: @"";
                    if (result.isFinal) dispatch_semaphore_signal(sem);
                } else if (error) {
                    errMsg = error.localizedDescription ?: @"speech_error";
                    dispatch_semaphore_signal(sem);
                }
            }];
            dispatch_semaphore_wait(sem, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(14 * NSEC_PER_SEC)));
            if (bestText.length > 0) {
                printf("{\"ok\":true,\"text\":\"%s\",\"on_device_ane\":%s}\n",
                       jsonEscape(bestText).UTF8String, rec.supportsOnDeviceRecognition ? "true" : "false");
                return 0;
            }
            NSString *e = errMsg.length > 0 ? errMsg : @"empty_or_unauthorized_tcc_speech";
            printf("{\"ok\":false,\"error\":\"%s\"}\n", jsonEscape(e).UTF8String);
            return 2;
        }

        // Live Full-Duplex Daemon Mode: bootstrap NSApplication (Accessory = no Dock icon, can present macOS Sequoia TCC permission sheets!)
        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyAccessory];
        [app finishLaunching];

        __block long long liveSeq = (long long)([[NSDate date] timeIntervalSince1970] * 1000.0);

        SFSpeechRecognizerAuthorizationStatus spAuth = [SFSpeechRecognizer authorizationStatus];
        if (spAuth == SFSpeechRecognizerAuthorizationStatusNotDetermined) {
            writeLiveStatus(liveFile, @"awaiting_permission", @"请在弹出的系统对话框中允许「语音识别」权限", NO, NO, @"", 0.0f, ++liveSeq);
            __block BOOL spDone = NO;
            __block SFSpeechRecognizerAuthorizationStatus grantedStatus = SFSpeechRecognizerAuthorizationStatusNotDetermined;
            [SFSpeechRecognizer requestAuthorization:^(SFSpeechRecognizerAuthorizationStatus status) {
                grantedStatus = status;
                spDone = YES;
            }];
            CFAbsoluteTime spDeadline = CFAbsoluteTimeGetCurrent() + 25.0;
            while (!spDone && CFAbsoluteTimeGetCurrent() < spDeadline) {
                [[NSRunLoop currentRunLoop] runMode:NSDefaultRunLoopMode beforeDate:[NSDate dateWithTimeIntervalSinceNow:0.05]];
            }
            spAuth = spDone ? grantedStatus : [SFSpeechRecognizer authorizationStatus];
        }
        if (spAuth != SFSpeechRecognizerAuthorizationStatusAuthorized) {
            fprintf(stderr, "ENV_SPEECH_PERMISSION_DENIED (status=%ld)\n", (long)spAuth);
            fflush(stderr);
            writeLiveStatus(liveFile, @"permission_denied", @"语音识别未授权：请在系统设置 → 隐私与安全性 → 语音识别 勾选 OmniPilotVoice", NO, NO, @"", 0.0f, ++liveSeq);
            return 2;
        }

        AVAuthorizationStatus micAuth = [AVCaptureDevice authorizationStatusForMediaType:AVMediaTypeAudio];
        if (micAuth == AVAuthorizationStatusNotDetermined) {
            writeLiveStatus(liveFile, @"awaiting_permission", @"请在弹出的系统对话框中允许「麦克风」权限", NO, NO, @"", 0.0f, ++liveSeq);
            __block BOOL micDone = NO;
            __block BOOL micOk = NO;
            [AVCaptureDevice requestAccessForMediaType:AVMediaTypeAudio completionHandler:^(BOOL granted) {
                micOk = granted;
                micDone = YES;
            }];
            CFAbsoluteTime micDeadline = CFAbsoluteTimeGetCurrent() + 25.0;
            while (!micDone && CFAbsoluteTimeGetCurrent() < micDeadline) {
                [[NSRunLoop currentRunLoop] runMode:NSDefaultRunLoopMode beforeDate:[NSDate dateWithTimeIntervalSinceNow:0.05]];
            }
            micAuth = micDone ? (micOk ? AVAuthorizationStatusAuthorized : AVAuthorizationStatusDenied)
                              : [AVCaptureDevice authorizationStatusForMediaType:AVMediaTypeAudio];
        }
        if (micAuth != AVAuthorizationStatusAuthorized) {
            fprintf(stderr, "ENV_MIC_PERMISSION_DENIED (status=%ld)\n", (long)micAuth);
            fflush(stderr);
            writeLiveStatus(liveFile, @"permission_denied", @"麦克风未授权：请在系统设置 → 隐私与安全性 → 麦克风 勾选 OmniPilotVoice", NO, NO, @"", 0.0f, ++liveSeq);
            return 2;
        }

        SFSpeechRecognizer *recognizer = [[SFSpeechRecognizer alloc] initWithLocale:[NSLocale localeWithLocaleIdentifier:localeId]];
        if (!recognizer || !recognizer.isAvailable) {
            fprintf(stderr, "ENV_SPEECH_RECOGNIZER_UNAVAILABLE\n");
            fflush(stderr);
            return 2;
        }

        void (^cleanupPid)(void) = ^{
            if (pidFile.length > 0) {
                [[NSFileManager defaultManager] removeItemAtPath:pidFile error:nil];
            }
        };

        signal(SIGTERM, SIG_IGN);
        signal(SIGINT, SIG_IGN);
        dispatch_source_t sigTerm = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGTERM, 0, dispatch_get_main_queue());
        dispatch_source_t sigInt = dispatch_source_create(DISPATCH_SOURCE_TYPE_SIGNAL, SIGINT, 0, dispatch_get_main_queue());
        dispatch_source_set_event_handler(sigTerm, ^{ cleanupPid(); exit(0); });
        dispatch_source_set_event_handler(sigInt, ^{ cleanupPid(); exit(0); });
        dispatch_resume(sigTerm);
        dispatch_resume(sigInt);

        AVAudioEngine *audioEngine = [[AVAudioEngine alloc] init];
        EchoSafeSpeaker *speaker = [[EchoSafeSpeaker alloc] init];
        dispatch_queue_t vadQueue = dispatch_queue_create("com.omni.ui.pilot.vad", DISPATCH_QUEUE_SERIAL);

        NSMutableArray<AVAudioPCMBuffer *> *preRollRing = [NSMutableArray arrayWithCapacity:20];
        const NSUInteger maxPreRoll = 18; // ~0.45s pre-roll
        __block SFSpeechAudioBufferRecognitionRequest *activeReq = nil;
        __block SFSpeechRecognitionTask *activeTask = nil;
        __block BOOL segmentEmitted = NO;
        __block BOOL segmentPartialEmitted = NO;
        __block NSString *segmentLatestText = @"";
        __block float segmentPeakRms = 0.0f;
        __block float adaptiveNoiseFloor = 0.004f;
        __block BOOL segmentIsPTT = NO;
        __block BOOL prevPTTActive = NO;
        __block BOOL voiceProcessingActive = NO;
        NSMutableData *segmentPcm16k = [NSMutableData dataWithCapacity:(16000 * 12 * 2)];
        __block CFAbsoluteTime lastVoiceTs = 0.0;
        __block CFAbsoluteTime segmentStartTs = 0.0;
        __block CFAbsoluteTime lastActivityTs = CFAbsoluteTimeGetCurrent();

        void (^finalizeFallbackIfNeeded)(void) = ^{
            BOOL hadClip = writeWav16kAtomically(clipFile, segmentPcm16k);
            if (!segmentEmitted && segmentLatestText.length > 0) {
                NSString *matchedGoal = nil;
                NSString *act = routeTranscript(segmentLatestText, YES, steerFile, wakeFile, activeLockFile, &segmentEmitted, &segmentPartialEmitted, &matchedGoal);
                BOOL woke = (act != nil);
                writeLiveStatusEx(liveFile, woke ? @"wake" : @"final", segmentLatestText, YES, woke, matchedGoal ?: @"", segmentPeakRms, ++liveSeq, hadClip ? clipFile : @"", adaptiveNoiseFloor, segmentIsPTT, voiceProcessingActive);
                if (woke && ttsAck) {
                    NSString *phrase = ([act isEqualToString:@"pause"] || [act isEqualToString:@"abort"]) ? @"已暂停" :
                                       ([act isEqualToString:@"teach_only"] ? @"切教学模式" : @"收到");
                    dispatch_async(dispatch_get_main_queue(), ^{ [speaker speakShortAck:phrase]; });
                }
            } else if (segmentIsPTT && hadClip) {
                writeLiveStatusEx(liveFile, @"final", segmentLatestText ?: @"", YES, NO, @"", segmentPeakRms, ++liveSeq, clipFile, adaptiveNoiseFloor, YES, voiceProcessingActive);
            }
            segmentLatestText = @"";
            segmentPeakRms = 0.0f;
            segmentIsPTT = NO;
            [segmentPcm16k setLength:0];
        };

        void (^closeSegment)(BOOL forceFallback) = ^(BOOL forceFallback) {
            if (activeReq) [activeReq endAudio];
            SFSpeechRecognitionTask *oldTask = activeTask;
            activeReq = nil;
            activeTask = nil;
            if (oldTask) {
                [oldTask finish];
                // Safety net only (3.0s) — never kill Apple ANE mid-finalization!
                dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(3000 * NSEC_PER_MSEC)), vadQueue, ^{
                    [oldTask cancel];
                });
            }
            if (forceFallback) {
                finalizeFallbackIfNeeded();
            }
        };

        AVAudioInputNode *inputNode = audioEngine.inputNode;
        // Enable Apple Siri/FaceTime hardware VoiceProcessingIO (near-field voice isolation + acoustic echo cancellation!)
        if (@available(macOS 10.15, *)) {
            NSError *vpErr = nil;
            if ([inputNode setVoiceProcessingEnabled:YES error:&vpErr]) {
                voiceProcessingActive = YES;
            }
        }
        AVAudioFormat *fmt = [inputNode outputFormatForBus:0];
        if (!fmt || fmt.sampleRate <= 0 || fmt.channelCount == 0) {
            cleanupPid();
            fprintf(stderr, "ENV_AUDIO_INPUT_UNAVAILABLE\n");
            fflush(stderr);
            return 2;
        }
        // CRITICAL: On Apple Silicon macOS, VoiceProcessingIO outputs 9-channel aggregate buffers which
        // SFSpeechAudioBufferRecognitionRequest rejects with code=1110 ("No speech detected").
        // Extracting ch[0] into a pure 1-channel standard mono buffer preserves 100% of Apple's hardware
        // Voice Isolation + AEC while restoring instant, accurate ANE speech recognition & 9x lower RAM!
        __block AVAudioFormat *monoFmt = [[AVAudioFormat alloc] initStandardFormatWithSampleRate:fmt.sampleRate channels:1];
        __block CFAbsoluteTime lastLiveEmitTs = 0.0;

        [inputNode installTapOnBus:0 bufferSize:1024 format:fmt block:^(AVAudioPCMBuffer *buffer, AVAudioTime *when) {
            (void)when;
            CFAbsoluteTime now = CFAbsoluteTimeGetCurrent();
            if (now < speaker.muteUntil) return;
            float rms = computeBufferRMS(buffer);
            AVAudioPCMBuffer *bufCopy = cloneMonoPCMBuffer(buffer, monoFmt);
            if (!bufCopy) return;
            BOOL pttNow = (pttLockFile.length > 0 && [[NSFileManager defaultManager] fileExistsAtPath:pttLockFile]);

            dispatch_async(vadQueue, ^{
                if (!activeReq) {
                    [preRollRing addObject:bufCopy];
                    while (preRollRing.count > maxPreRoll) {
                        [preRollRing removeObjectAtIndex:0];
                    }
                    if (!pttNow && rms < 0.030f) {
                        adaptiveNoiseFloor = adaptiveNoiseFloor * 0.96f + rms * 0.04f;
                        if (adaptiveNoiseFloor < 0.0025f) adaptiveNoiseFloor = 0.0025f;
                        if (adaptiveNoiseFloor > 0.018f) adaptiveNoiseFloor = 0.018f;
                    }
                    float effOnset = fmaxf(voiceProcessingActive ? fmaxf(vadThreshold, 0.0085f) : vadThreshold, adaptiveNoiseFloor * 1.85f);
                    if (pttNow || rms >= effOnset) {
                        lastVoiceTs = now;
                        segmentStartTs = now;
                        lastActivityTs = now;
                        segmentEmitted = NO;
                        segmentPartialEmitted = NO;
                        segmentLatestText = @"";
                        segmentPeakRms = rms;
                        segmentIsPTT = pttNow;
                        prevPTTActive = pttNow;
                        [segmentPcm16k setLength:0];
                        SFSpeechAudioBufferRecognitionRequest *req = [[SFSpeechAudioBufferRecognitionRequest alloc] init];
                        req.shouldReportPartialResults = YES;
                        req.taskHint = SFSpeechRecognitionTaskHintDictation;
                        req.contextualStrings = @[
                            @"天枢", @"天枢星", @"TIANSHU", @"你好天枢",
                            @"贾维斯", @"小贾", @"Jarvis", @"领航员", @"Omni", @"OmniPilot", @"小智", @"副驾",
                            @"微信", @"访达", @"系统设置", @"浏览器", @"计算器", @"备忘录", @"终端",
                            @"钉钉", @"飞书", @"企业微信", @"打开", @"发送", @"消息", @"搜索", @"查看", @"停止", @"暂停", @"真好用",
                            @"认主", @"声纹", @"知识库", @"屏幕"
                        ];
                        if (recognizer.supportsOnDeviceRecognition) {
                            req.requiresOnDeviceRecognition = YES;
                        }
                        for (AVAudioPCMBuffer *pre in preRollRing) {
                            [req appendAudioPCMBuffer:pre];
                            appendPCMTo16kRing(pre, segmentPcm16k);
                        }
                        [preRollRing removeAllObjects];
                        [req appendAudioPCMBuffer:bufCopy];
                        appendPCMTo16kRing(bufCopy, segmentPcm16k);
                        activeReq = req;
                        __weak SFSpeechAudioBufferRecognitionRequest *weakReq = req;
                        activeTask = [recognizer recognitionTaskWithRequest:req resultHandler:^(SFSpeechRecognitionResult *result, NSError *error) {
                            if (!result) {
                                if (error) {
                                    dispatch_async(vadQueue, ^{
                                        if (activeReq == weakReq || segmentLatestText.length > 0) {
                                            closeSegment(YES);
                                        }
                                    });
                                }
                                return;
                            }
                            NSString *transcript = result.bestTranscription.formattedString ?: @"";
                            if (transcript.length >= 2) {
                                static NSRegularExpression *leadRe = nil;
                                static NSRegularExpression *midRe = nil;
                                static dispatch_once_t onceToken;
                                dispatch_once(&onceToken, ^{
                                    leadRe = [NSRegularExpression regularExpressionWithPattern:@"^((?:(?:你好|嗨|嘿|呼叫|喂)[，,、\\s]*)?)(?:天\\s*枢\\s*星|天\\s*书|天\\s*舒|天\\s*殊|添\\s*书|甜\\s*书|天\\s*苏|天\\s*鼠|天\\s*署|天\\s*姝|天\\s*淑|天\\s*蔬|天\\s*梳|天\\s*树|天\\s*叔|天\\s*输|天\\s*属|天\\s*术|田\\s*叔|田\\s*书|填\\s*书|天\\s*数(?!(?:不够|太多|太少|太长|统计|计算|上限|限制))|听\\s*书(?!(?:软件|模式|功能|平台|app)))(?!一样)" options:NSRegularExpressionCaseInsensitive error:nil];
                                    midRe = [NSRegularExpression regularExpressionWithPattern:@"(?<![看像本部字])(?<!简直是)(?<!真是)(?<!都是)(?:天\\s*书|天\\s*舒|天\\s*殊|添\\s*书|甜\\s*书|天\\s*苏|天\\s*鼠|天\\s*署|天\\s*姝|天\\s*淑|天\\s*蔬|天\\s*梳|天\\s*叔|填\\s*书|田\\s*书)(?!一样)" options:0 error:nil];
                                });
                                if (leadRe) {
                                    transcript = [leadRe stringByReplacingMatchesInString:transcript options:0 range:NSMakeRange(0, transcript.length) withTemplate:@"$1天枢"];
                                }
                                if (midRe) {
                                    transcript = [midRe stringByReplacingMatchesInString:transcript options:0 range:NSMakeRange(0, transcript.length) withTemplate:@"天枢"];
                                }
                            }
                            BOOL isFin = result.isFinal;
                            dispatch_async(vadQueue, ^{
                                if (transcript.length > 0) {
                                    segmentLatestText = transcript;
                                }
                                NSString *matchedGoal = nil;
                                NSString *act = routeTranscript(transcript, isFin, steerFile, wakeFile, activeLockFile, &segmentEmitted, &segmentPartialEmitted, &matchedGoal);
                                BOOL woke = (act != nil);
                                if (transcript.length > 0) {
                                    BOOL wroteClip = writeWav16kAtomically(clipFile, segmentPcm16k);
                                    lastLiveEmitTs = CFAbsoluteTimeGetCurrent();
                                    writeLiveStatusEx(liveFile, woke ? @"wake" : (isFin ? @"final" : @"hearing"), transcript, isFin, woke, matchedGoal ?: @"", segmentPeakRms, ++liveSeq, wroteClip ? clipFile : @"", adaptiveNoiseFloor, segmentIsPTT, voiceProcessingActive);
                                }
                                if (woke) {
                                    lastActivityTs = CFAbsoluteTimeGetCurrent();
                                    if (ttsAck) {
                                        NSString *phrase = ([act isEqualToString:@"pause"] || [act isEqualToString:@"abort"]) ? @"已暂停" :
                                                           ([act isEqualToString:@"teach_only"] ? @"切教学模式" : @"收到");
                                        dispatch_async(dispatch_get_main_queue(), ^{ [speaker speakShortAck:phrase]; });
                                    }
                                }
                                if (isFin) {
                                    segmentLatestText = @"";
                                    segmentIsPTT = NO;
                                    [segmentPcm16k setLength:0];
                                    closeSegment(NO);
                                }
                            });
                        }];
                    }
                } else {
                    [activeReq appendAudioPCMBuffer:bufCopy];
                    appendPCMTo16kRing(bufCopy, segmentPcm16k);
                    if (rms > segmentPeakRms) segmentPeakRms = rms;
                    if ((now - lastLiveEmitTs) >= 0.22) {
                        lastLiveEmitTs = now;
                        writeLiveStatusEx(liveFile, @"hearing", segmentLatestText ?: @"", NO, NO, @"", rms, ++liveSeq, @"", adaptiveNoiseFloor, segmentIsPTT, voiceProcessingActive);
                    }
                    if (pttNow) {
                        segmentIsPTT = YES;
                        prevPTTActive = YES;
                        lastVoiceTs = now;
                    } else if (prevPTTActive && !pttNow) {
                        prevPTTActive = NO;
                        closeSegment(YES);
                    } else {
                        float effHold = fmaxf(vadThreshold * 0.70f, adaptiveNoiseFloor * 1.25f);
                        if (rms >= effHold) lastVoiceTs = now;
                        if ((now - lastVoiceTs) >= 0.85 || (now - segmentStartTs) >= 22.0) {
                            closeSegment(YES);
                        }
                    }
                }
            });
        }];

        NSError *startErr = nil;
        [audioEngine prepare];
        if (![audioEngine startAndReturnError:&startErr] && voiceProcessingActive) {
            // Graceful fallback for unusual Bluetooth/virtual audio devices that reject VoiceProcessingIO
            [inputNode removeTapOnBus:0];
            if (@available(macOS 10.15, *)) {
                [inputNode setVoiceProcessingEnabled:NO error:nil];
            }
            voiceProcessingActive = NO;
            fmt = [inputNode outputFormatForBus:0];
            monoFmt = [[AVAudioFormat alloc] initStandardFormatWithSampleRate:fmt.sampleRate channels:1];
            if (fmt && fmt.sampleRate > 0 && fmt.channelCount > 0) {
                [inputNode installTapOnBus:0 bufferSize:1024 format:fmt block:^(AVAudioPCMBuffer *buffer, AVAudioTime *when) {
                    (void)when;
                    CFAbsoluteTime now = CFAbsoluteTimeGetCurrent();
                    if (now < speaker.muteUntil) return;
                    float rms = computeBufferRMS(buffer);
                    AVAudioPCMBuffer *bufCopy = cloneMonoPCMBuffer(buffer, monoFmt);
                    if (!bufCopy) return;
                    BOOL pttNow = (pttLockFile.length > 0 && [[NSFileManager defaultManager] fileExistsAtPath:pttLockFile]);
                    dispatch_async(vadQueue, ^{
                        if (!activeReq) {
                            [preRollRing addObject:bufCopy];
                            while (preRollRing.count > maxPreRoll) [preRollRing removeObjectAtIndex:0];
                            if (!pttNow && rms < 0.030f) {
                                adaptiveNoiseFloor = adaptiveNoiseFloor * 0.96f + rms * 0.04f;
                                if (adaptiveNoiseFloor < 0.0025f) adaptiveNoiseFloor = 0.0025f;
                                if (adaptiveNoiseFloor > 0.018f) adaptiveNoiseFloor = 0.018f;
                            }
                            float effOnset = fmaxf(vadThreshold, adaptiveNoiseFloor * 1.85f);
                            if (pttNow || rms >= effOnset) {
                                lastVoiceTs = now; segmentStartTs = now; lastActivityTs = now;
                                segmentEmitted = NO; segmentPartialEmitted = NO; segmentLatestText = @"";
                                segmentPeakRms = rms; segmentIsPTT = pttNow; prevPTTActive = pttNow;
                                [segmentPcm16k setLength:0];
                                SFSpeechAudioBufferRecognitionRequest *req = [[SFSpeechAudioBufferRecognitionRequest alloc] init];
                                req.shouldReportPartialResults = YES;
                                req.taskHint = SFSpeechRecognitionTaskHintDictation;
                                if (recognizer.supportsOnDeviceRecognition) req.requiresOnDeviceRecognition = YES;
                                for (AVAudioPCMBuffer *pre in preRollRing) { [req appendAudioPCMBuffer:pre]; appendPCMTo16kRing(pre, segmentPcm16k); }
                                [preRollRing removeAllObjects];
                                [req appendAudioPCMBuffer:bufCopy]; appendPCMTo16kRing(bufCopy, segmentPcm16k);
                                activeReq = req;
                                __weak SFSpeechAudioBufferRecognitionRequest *weakReq = req;
                                activeTask = [recognizer recognitionTaskWithRequest:req resultHandler:^(SFSpeechRecognitionResult *result, NSError *error) {
                                    if (!result) { if (error) { dispatch_async(vadQueue, ^{ if (activeReq == weakReq || segmentLatestText.length > 0) closeSegment(YES); }); } return; }
                                    NSString *transcript = result.bestTranscription.formattedString ?: @"";
                                    BOOL isFin = result.isFinal;
                                    dispatch_async(vadQueue, ^{
                                        if (transcript.length > 0) segmentLatestText = transcript;
                                        NSString *matchedGoal = nil;
                                        NSString *act = routeTranscript(transcript, isFin, steerFile, wakeFile, activeLockFile, &segmentEmitted, &segmentPartialEmitted, &matchedGoal);
                                        BOOL woke = (act != nil);
                                        if (transcript.length > 0) {
                                            BOOL wroteClip = writeWav16kAtomically(clipFile, segmentPcm16k);
                                            lastLiveEmitTs = CFAbsoluteTimeGetCurrent();
                                            writeLiveStatusEx(liveFile, woke ? @"wake" : (isFin ? @"final" : @"hearing"), transcript, isFin, woke, matchedGoal ?: @"", segmentPeakRms, ++liveSeq, wroteClip ? clipFile : @"", adaptiveNoiseFloor, segmentIsPTT, voiceProcessingActive);
                                        }
                                        if (woke) lastActivityTs = CFAbsoluteTimeGetCurrent();
                                        if (isFin) { segmentLatestText = @""; segmentIsPTT = NO; [segmentPcm16k setLength:0]; closeSegment(NO); }
                                    });
                                }];
                            }
                        } else {
                            [activeReq appendAudioPCMBuffer:bufCopy]; appendPCMTo16kRing(bufCopy, segmentPcm16k);
                            if (rms > segmentPeakRms) segmentPeakRms = rms;
                            if (pttNow) { segmentIsPTT = YES; prevPTTActive = YES; lastVoiceTs = now; }
                            else if (prevPTTActive && !pttNow) { prevPTTActive = NO; closeSegment(YES); }
                            else {
                                float effHold = fmaxf(vadThreshold * 0.70f, adaptiveNoiseFloor * 1.25f);
                                if (rms >= effHold) lastVoiceTs = now;
                                if ((now - lastVoiceTs) >= 0.85 || (now - segmentStartTs) >= 22.0) closeSegment(YES);
                            }
                        }
                    });
                }];
                startErr = nil;
                [audioEngine prepare];
                [audioEngine startAndReturnError:&startErr];
            }
        }
        if (startErr || !audioEngine.isRunning) {
            cleanupPid();
            fprintf(stderr, "ENV_AUDIO_ENGINE_START_FAILED:%s\n", (startErr ? startErr.localizedDescription.UTF8String : "unknown"));
            fflush(stderr);
            return 2;
        }
        if (pidFile.length > 0) {
            NSString *ps = [NSString stringWithFormat:@"%d", getpid()];
            [ps writeToFile:pidFile atomically:YES encoding:NSUTF8StringEncoding error:nil];
        }
        fprintf(stderr, "VOICE_DAEMON_READY pid=%d locale=%s on_device_ane=%s voice_processing=%s in_ch=%u mono_extract=true vad=%.4f sample_rate=%.0f\n",
                getpid(), localeId.UTF8String, recognizer.supportsOnDeviceRecognition ? "true" : "false",
                voiceProcessingActive ? "true" : "false", fmt.channelCount, vadThreshold, fmt.sampleRate);
        fflush(stderr);
        writeLiveStatusEx(liveFile, @"listening", @"", NO, NO, @"", 0.0f, ++liveSeq, @"", adaptiveNoiseFloor, NO, voiceProcessingActive);

        dispatch_source_t watchdog = dispatch_source_create(DISPATCH_SOURCE_TYPE_TIMER, 0, 0, dispatch_get_main_queue());
        dispatch_source_set_timer(watchdog, dispatch_time(DISPATCH_TIME_NOW, 5 * NSEC_PER_SEC), 5 * NSEC_PER_SEC, 1 * NSEC_PER_SEC);
        dispatch_source_set_event_handler(watchdog, ^{
            double idle = CFAbsoluteTimeGetCurrent() - lastActivityTs;
            if (idleTimeoutSec > 0 && idle >= idleTimeoutSec) {
                [audioEngine stop];
                [inputNode removeTapOnBus:0];
                cleanupPid();
                exit(0);
            }
        });
        dispatch_resume(watchdog);

        [[NSRunLoop mainRunLoop] run];
    }
    return 0;
}
