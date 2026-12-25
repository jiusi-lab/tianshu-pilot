// OmniPilotBar.m — Native Cocoa Dark Vibrancy + Transparent Built-in WKWebView Liquid-Glass Command Bar
// Compiles in <0.6s (`clang -O2 -fobjc-arc -framework Cocoa -framework WebKit`).
// Zero Electron (~130KB bundle), 0% idle CPU, native POSIX AF_UNIX warm daemon RPC (<1ms dispatch).

#import <ApplicationServices/ApplicationServices.h>
#import <Cocoa/Cocoa.h>
#import <CoreGraphics/CoreGraphics.h>
#import <ImageIO/ImageIO.h>
#import <ScreenCaptureKit/ScreenCaptureKit.h>
#import <Security/Security.h>
#import <WebKit/WebKit.h>
#import <dlfcn.h>
#import <signal.h>
#import <sys/socket.h>
#import <sys/stat.h>
#import <sys/un.h>
#import <unistd.h>

@interface NonActivatingGlassPanel : NSPanel
@end

@implementation NonActivatingGlassPanel
- (BOOL)canBecomeKeyWindow { return YES; }
- (BOOL)canBecomeMainWindow { return NO; }

- (BOOL)dispatchEditAction:(SEL)action {
    if (self.firstResponder && [NSApp sendAction:action to:self.firstResponder from:self]) {
        return YES;
    }
    return [NSApp sendAction:action to:nil from:self];
}

- (BOOL)performKeyEquivalent:(NSEvent *)event {
    if (event.type == NSEventTypeKeyDown) {
        NSEventModifierFlags mods = event.modifierFlags & NSEventModifierFlagDeviceIndependentFlagsMask;
        NSString *ch = [event.charactersIgnoringModifiers lowercaseString];
        if (mods == NSEventModifierFlagCommand) {
            if ([ch isEqualToString:@"v"]) return [self dispatchEditAction:@selector(paste:)];
            if ([ch isEqualToString:@"c"]) return [self dispatchEditAction:@selector(copy:)];
            if ([ch isEqualToString:@"x"]) return [self dispatchEditAction:@selector(cut:)];
            if ([ch isEqualToString:@"a"]) return [self dispatchEditAction:@selector(selectAll:)];
            if ([ch isEqualToString:@"z"]) return [self dispatchEditAction:@selector(undo:)];
        } else if (mods == (NSEventModifierFlagCommand | NSEventModifierFlagShift)) {
            if ([ch isEqualToString:@"z"]) return [self dispatchEditAction:@selector(redo:)];
        }
    }
    return [super performKeyEquivalent:event];
}
@end

@interface OmniPilotAppDelegate : NSObject <NSApplicationDelegate, WKScriptMessageHandler, WKNavigationDelegate>
@property (strong) NSStatusItem *statusItem;
@property (strong) NonActivatingGlassPanel *panel;
@property (strong) NSVisualEffectView *glassView;
@property (strong) WKWebView *webView;
@property (strong) NonActivatingGlassPanel *orbPanel;
@property (strong) WKWebView *orbWebView;
@property (strong) NSPanel *subtitlePanel;
@property (strong) WKWebView *subtitleWebView;
@property (assign) BOOL orbWebReady;
@property (assign) BOOL subWebReady;
@property (strong) NSDictionary *pendingHudPayload;
@property (strong) NSTimer *hudPollTimer;
@property (strong) NSTimer *permWatchTimer;
@property (strong) NSTimer *statusBarWatchTimer;
@property (assign) BOOL lastKnownAppAx;
@property (assign) BOOL lastKnownAppScr;
@property (assign) long long lastHudSeq;
@property (assign) NSUInteger hudHideGen;
@property (strong) NSMutableDictionary *settings;
@property (strong) NSMutableArray *history;
@property (strong) NSTask *daemonTask;
@property (strong) NSTask *activeTask;
@property (copy) NSString *lastReportPath;
@property (strong) NSTimer *voicePollTimer;
@property (assign) long long lastVoiceSeq;
@property (assign) unsigned long long lastWakeOffset;
@property (assign) unsigned long long lastSteerOffset;
@property (assign) BOOL isRunActive;
@property (assign) int hostBridgeFd;
@property (assign) BOOL hostBridgeStopping;
@end

@implementation OmniPilotAppDelegate

#pragma mark - Paths & Non-Secret Persistence

- (NSString *)configDir {
    NSString *dir = [NSHomeDirectory() stringByAppendingPathComponent:@".config/omni-ui-pilot"];
    [[NSFileManager defaultManager] createDirectoryAtPath:dir withIntermediateDirectories:YES attributes:nil error:nil];
    return dir;
}

- (NSString *)voiceCacheDir {
    NSString *dir = [NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot"];
    [[NSFileManager defaultManager] createDirectoryAtPath:dir withIntermediateDirectories:YES attributes:nil error:nil];
    return dir;
}
- (NSString *)settingsPath   { return [[self configDir] stringByAppendingPathComponent:@"settings.json"]; }
- (NSString *)apiKeyVaultPath { return [[self configDir] stringByAppendingPathComponent:@".api_key"]; }
- (NSString *)historyPath    { return [[self configDir] stringByAppendingPathComponent:@"history.json"]; }
- (NSString *)steerPath      { return [[self voiceCacheDir] stringByAppendingPathComponent:@"steer.jsonl"]; }
- (NSString *)wakeQueuePath  { return [[self voiceCacheDir] stringByAppendingPathComponent:@"wake_queue.jsonl"]; }
- (NSString *)voiceLivePath  { return [[self voiceCacheDir] stringByAppendingPathComponent:@"voice_live.json"]; }
- (NSString *)pilotHudPath   { return [[self voiceCacheDir] stringByAppendingPathComponent:@"pilot_hud.json"]; }
- (NSString *)activeLockPath { return [[self voiceCacheDir] stringByAppendingPathComponent:@"omni_active_run.lock"]; }
- (NSString *)socketPath       { return [NSString stringWithFormat:@"/tmp/omni-ui-pilot-%u.sock", (unsigned int)getuid()]; }
- (NSString *)daemonPidPath    { return [NSString stringWithFormat:@"/tmp/omni-ui-pilot-%u.pid", (unsigned int)getuid()]; }
- (NSString *)hostBridgePath   { return [NSString stringWithFormat:@"/tmp/omni-ui-pilot-host-%u.sock", (unsigned int)getuid()]; }
- (NSString *)daemonScriptPath {
    NSString *wb = self.settings[@"workbench_script"] ?: @"";
    if (wb.length > 0) {
        NSString *p = [[wb stringByDeletingLastPathComponent] stringByAppendingPathComponent:@"omni_daemon.py"];
        if ([[NSFileManager defaultManager] fileExistsAtPath:p]) return p;
    }
    return [[self detectRepoRoot] stringByAppendingPathComponent:@"scripts/omni_daemon.py"];
}

- (NSString *)detectPythonBin {
    NSString *root = [self detectRepoRoot];
    NSString *home = NSHomeDirectory();
    NSArray<NSString *> *cands = @[
        [home stringByAppendingPathComponent:@".local/share/omni-ui-pilot/venv/bin/python3"],
        [root stringByAppendingPathComponent:@".venv/bin/python3"],
        [root stringByAppendingPathComponent:@"venv/bin/python3"],
        [home stringByAppendingPathComponent:@".qoder/skills/omni-ui-pilot/.venv/bin/python3"],
        [home stringByAppendingPathComponent:@".agents/skills/omni-ui-pilot/.venv/bin/python3"],
        [home stringByAppendingPathComponent:@".claude/skills/omni-ui-pilot/.venv/bin/python3"],
        [home stringByAppendingPathComponent:@".gemini/config/skills/omni-ui-pilot/.venv/bin/python3"],
        [home stringByAppendingPathComponent:@"pythonProject/venv/bin/python3"],
        @"/opt/homebrew/bin/python3",
        @"/usr/local/bin/python3",
        @"/usr/bin/python3"
    ];
    NSFileManager *fm = [NSFileManager defaultManager];
    for (NSString *c in cands) {
        if ([fm isExecutableFileAtPath:c]) return c;
    }
    return @"/usr/bin/python3";
}

- (NSString *)detectRepoRoot {
    NSString *resDir = [[NSBundle mainBundle] resourcePath];
    if (resDir.length > 0 && [[NSFileManager defaultManager] fileExistsAtPath:[resDir stringByAppendingPathComponent:@"scripts/workbench.py"]]) {
        return resDir;
    }
    NSString *bundleParent = [[[[NSBundle mainBundle] bundlePath] stringByDeletingLastPathComponent] stringByDeletingLastPathComponent];
    NSArray<NSString *> *cands = @[
        bundleParent,
        [NSHomeDirectory() stringByAppendingPathComponent:@".agents/skills/omni-ui-pilot"],
        [NSHomeDirectory() stringByAppendingPathComponent:@".claude/skills/omni-ui-pilot"],
        [NSHomeDirectory() stringByAppendingPathComponent:@".qoder/skills/omni-ui-pilot"],
        [NSHomeDirectory() stringByAppendingPathComponent:@".gemini/config/skills/omni-ui-pilot"]
    ];
    NSFileManager *fm = [NSFileManager defaultManager];
    for (NSString *c in cands) {
        if ([fm fileExistsAtPath:[c stringByAppendingPathComponent:@"scripts/workbench.py"]]) return c;
    }
    return bundleParent;
}

- (void)loadState {
    NSString *root = [self detectRepoRoot];
    self.settings = [@{
        @"platform": @"macos",
        @"backend": @"openai_compat",
        @"endpoint": @"http://127.0.0.1:11434/v1/chat/completions",
        @"model": @"ui-tars-7b",
        @"api_key_env": @"OPENAI_API_KEY",
        @"text_only_ocr": @NO,
        @"background_mode": @YES,
        @"atomic_restore": @NO,
        @"teach_mode": @NO,
        @"permission_mode": @"standard",
        @"scene_mode": @"office",
        @"hud_orb": @YES,
        @"target_app": @"",
        @"ssh_target": @"",
        @"ssh_port": @22,
        @"active_scope": @"local",
        @"active_remote_id": @"",
        @"browser_engine": @"web",
        @"kb_dir": @"",
        @"remote_nodes": @[],
        @"python_bin": [self detectPythonBin],
        @"workbench_script": [root stringByAppendingPathComponent:@"scripts/workbench.py"]
    } mutableCopy];

    NSData *d = [NSData dataWithContentsOfFile:[self settingsPath]];
    if (d) {
        id obj = [NSJSONSerialization JSONObjectWithData:d options:0 error:nil];
        if ([obj isKindOfClass:[NSDictionary class]]) [self.settings addEntriesFromDictionary:(NSDictionary *)obj];
    }
    id configuredPython = self.settings[@"python_bin"];
    if (![configuredPython isKindOfClass:[NSString class]] ||
        ![[NSFileManager defaultManager] isExecutableFileAtPath:configuredPython]) {
        self.settings[@"python_bin"] = [self detectPythonBin];
    }
    NSString *bundledWb = [[[NSBundle mainBundle] resourcePath] stringByAppendingPathComponent:@"scripts/workbench.py"];
    NSString *curWb = self.settings[@"workbench_script"] ?: @"";
    // Always prefer the self-contained scripts bundled inside OmniPilot.app (avoids ~/Desktop TCC folder blocks!)
    if ([[NSFileManager defaultManager] fileExistsAtPath:bundledWb] &&
        (![[NSFileManager defaultManager] fileExistsAtPath:curWb] || [curWb containsString:@"/Desktop/"] || [curWb containsString:@"/OmniPilot.app/"])) {
        self.settings[@"workbench_script"] = bundledWb;
    } else if (![[NSFileManager defaultManager] fileExistsAtPath:curWb]) {
        self.settings[@"workbench_script"] = [root stringByAppendingPathComponent:@"scripts/workbench.py"];
    }

    self.history = [NSMutableArray array];
    NSData *hd = [NSData dataWithContentsOfFile:[self historyPath]];
    if (hd) {
        id hobj = [NSJSONSerialization JSONObjectWithData:hd options:0 error:nil];
        if ([hobj isKindOfClass:[NSArray class]]) [self.history addObjectsFromArray:(NSArray *)hobj];
    }
    [self refreshLastReportPath];
}

- (void)saveSettings {
    [self.settings removeObjectForKey:@"api_key"];
    NSData *d = [NSJSONSerialization dataWithJSONObject:self.settings options:NSJSONWritingPrettyPrinted error:nil];
    if (d) [d writeToFile:[self settingsPath] atomically:YES];
}

- (NSString *)loadApiKeyFromKeychain {
    NSDictionary *query = @{
        (__bridge id)kSecClass: (__bridge id)kSecClassGenericPassword,
        (__bridge id)kSecAttrService: @"ai.tianshu.omni-ui-pilot.byom",
        (__bridge id)kSecAttrAccount: @"primary_api_key",
        (__bridge id)kSecReturnData: @YES,
        (__bridge id)kSecMatchLimit: (__bridge id)kSecMatchLimitOne
    };
    CFTypeRef result = NULL;
    OSStatus st = SecItemCopyMatching((__bridge CFDictionaryRef)query, &result);
    if (st == errSecSuccess && result != NULL) {
        NSData *data = (__bridge_transfer NSData *)result;
        NSString *s = [[NSString alloc] initWithData:data encoding:NSUTF8StringEncoding];
        return [(s ?: @"") stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    }
    return @"";
}

- (void)saveApiKeyToVault:(NSString *)rawKey {
    NSString *trimmed = [(rawKey ?: @"") stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (trimmed.length == 0) return;
    NSData *secData = [trimmed dataUsingEncoding:NSUTF8StringEncoding];
    NSDictionary *baseQuery = @{
        (__bridge id)kSecClass: (__bridge id)kSecClassGenericPassword,
        (__bridge id)kSecAttrService: @"ai.tianshu.omni-ui-pilot.byom",
        (__bridge id)kSecAttrAccount: @"primary_api_key"
    };
    SecItemDelete((__bridge CFDictionaryRef)baseQuery);
    NSMutableDictionary *addQuery = [baseQuery mutableCopy];
    addQuery[(__bridge id)kSecValueData] = secData;
    addQuery[(__bridge id)kSecAttrAccessible] = (__bridge id)kSecAttrAccessibleAfterFirstUnlock;
    OSStatus st = SecItemAdd((__bridge CFDictionaryRef)addQuery, NULL);
    NSString *vp = [self apiKeyVaultPath];
    if (st == errSecSuccess) {
        // Key safely stored in macOS Login Keychain; remove legacy plaintext file if present.
        [[NSFileManager defaultManager] removeItemAtPath:vp error:nil];
        return;
    }
    // Fallback to 0600 local vault file if Keychain is locked/unavailable
    [trimmed writeToFile:vp atomically:YES encoding:NSUTF8StringEncoding error:nil];
    chmod([vp UTF8String], 0600);
}

- (void)clearApiKeyVault {
    NSDictionary *baseQuery = @{
        (__bridge id)kSecClass: (__bridge id)kSecClassGenericPassword,
        (__bridge id)kSecAttrService: @"ai.tianshu.omni-ui-pilot.byom",
        (__bridge id)kSecAttrAccount: @"primary_api_key"
    };
    SecItemDelete((__bridge CFDictionaryRef)baseQuery);
    [[NSFileManager defaultManager] removeItemAtPath:[self apiKeyVaultPath] error:nil];
}

- (NSString *)maskedApiKeyPreview {
    NSString *s = [self loadApiKeyFromKeychain];
    if (s.length == 0) {
        NSString *raw = [NSString stringWithContentsOfFile:[self apiKeyVaultPath] encoding:NSUTF8StringEncoding error:nil];
        s = [(raw ?: @"") stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    }
    if (s.length == 0) return @"";
    if (s.length <= 10) {
        if (s.length >= 5) return [NSString stringWithFormat:@"%@••••••%@", [s substringToIndex:2], [s substringFromIndex:s.length - 2]];
        return @"••••••";
    }
    return [NSString stringWithFormat:@"%@••••••••••%@", [s substringToIndex:7], [s substringFromIndex:s.length - 4]];
}

- (BOOL)looksLikeEnvVarName:(NSString *)s {
    if (s.length < 3) return NO;
    NSString *chk = [s hasPrefix:@"$"] ? [s substringFromIndex:1] : s;
    if (chk.length < 3) return NO;
    NSRegularExpression *rx = [NSRegularExpression regularExpressionWithPattern:@"^[A-Z][A-Z0-9_]{2,}$" options:0 error:nil];
    return [rx numberOfMatchesInString:chk options:0 range:NSMakeRange(0, chk.length)] > 0;
}

- (void)appendHistoryEntry:(NSDictionary *)entry {
    [self.history insertObject:entry atIndex:0];
    while (self.history.count > 20) [self.history removeLastObject];
    NSData *d = [NSJSONSerialization dataWithJSONObject:self.history options:NSJSONWritingPrettyPrinted error:nil];
    if (d) [d writeToFile:[self historyPath] atomically:YES];
}

- (void)refreshLastReportPath {
    NSString *ptr = [NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot/last_report.txt"];
    NSString *p = [[NSString stringWithContentsOfFile:ptr encoding:NSUTF8StringEncoding error:nil]
                   stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    self.lastReportPath = (p.length > 0 && [[NSFileManager defaultManager] fileExistsAtPath:p]) ? p : @"";
}

#pragma mark - Native C POSIX AF_UNIX Warm Daemon RPC

static BOOL omniWriteAllFD(int fd, const uint8_t *bytes, size_t len) {
    size_t sent = 0;
    while (sent < len) {
        ssize_t n = write(fd, bytes + sent, len - sent);
        if (n <= 0) return NO;
        sent += (size_t)n;
    }
    return YES;
}

- (NSDictionary *)sendWarmDaemonRPC:(NSDictionary *)payload timeoutSec:(int)timeoutSec {
    NSString *sp = [self socketPath];
    if (![[NSFileManager defaultManager] fileExistsAtPath:sp]) return nil;
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return nil;
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    const char *cpath = [sp UTF8String];
    if (!cpath || strlen(cpath) >= sizeof(addr.sun_path)) { close(fd); return nil; }
    strncpy(addr.sun_path, cpath, sizeof(addr.sun_path) - 1);
    struct timeval tv;
    tv.tv_sec = timeoutSec;
    tv.tv_usec = 0;
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        close(fd);
        return nil;
    }
    NSData *reqData = [NSJSONSerialization dataWithJSONObject:payload options:0 error:nil];
    if (!reqData) { close(fd); return nil; }
    NSMutableData *wire = [reqData mutableCopy];
    [wire appendBytes:"\n" length:1];
    if (!omniWriteAllFD(fd, wire.bytes, wire.length)) { close(fd); return nil; }
    NSMutableData *buf = [NSMutableData data];
    char chunk[8192];
    ssize_t n = 0;
    while ((n = read(fd, chunk, sizeof(chunk))) > 0) {
        [buf appendBytes:chunk length:(NSUInteger)n];
        if (memchr(chunk, '\n', (size_t)n) != NULL) break;
    }
    close(fd);
    id parsed = buf.length ? [NSJSONSerialization JSONObjectWithData:buf options:0 error:nil] : nil;
    if ([parsed isKindOfClass:[NSDictionary class]]) return parsed;
    // The request was written in full. No reply does not mean no action took place.
    if ([payload[@"op"] isEqual:@"copilot"] && [payload[@"goal"] containsString:@"群"]) {
        return @{@"ok": @NO, @"status": @"REVIEW",
                 @"verdict_reason": @"未收到群聊任务的执行结果。请先检查聊天记录和草稿，避免重复发送。"};
    }
    return nil;
}

#pragma mark - Native Host Capture & Window Bridge (macOS 14-26.5 Tahoe ScreenCaptureKit + Quartz)

- (NSDictionary *)captureViaHostBridgeForWindowId:(CGWindowID)winId rect:(CGRect)reqRect mode:(NSString *)mode {
    __block CGImageRef captured = NULL;
    __block NSString *engineUsed = @"quartz";

    if (@available(macOS 14.0, *)) {
        if (NSClassFromString(@"SCScreenshotManager") != nil && NSClassFromString(@"SCShareableContent") != nil) {
            dispatch_semaphore_t semContent = dispatch_semaphore_create(0);
            __block SCShareableContent *scContent = nil;
            [SCShareableContent getShareableContentExcludingDesktopWindows:NO
                                                       onScreenWindowsOnly:YES
                                                         completionHandler:^(SCShareableContent * _Nullable content, NSError * _Nullable error) {
                scContent = content;
                dispatch_semaphore_signal(semContent);
            }];
            dispatch_semaphore_wait(semContent, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(2.5 * NSEC_PER_SEC)));

            if (scContent != nil) {
                SCContentFilter *filter = nil;
                double logicalW = 0.0;
                double logicalH = 0.0;
                if ([mode isEqualToString:@"window"] && winId > 0) {
                    SCWindow *matched = nil;
                    for (SCWindow *w in scContent.windows) {
                        if (w.windowID == winId) { matched = w; break; }
                    }
                    if (matched != nil) {
                        filter = [[SCContentFilter alloc] initWithDesktopIndependentWindow:matched];
                        logicalW = matched.frame.size.width;
                        logicalH = matched.frame.size.height;
                    }
                } else {
                    CGDirectDisplayID mainDid = CGMainDisplayID();
                    SCDisplay *disp = nil;
                    for (SCDisplay *d in scContent.displays) {
                        if (d.displayID == mainDid) { disp = d; break; }
                    }
                    if (!disp) disp = scContent.displays.firstObject;
                    if (disp != nil) {
                        filter = [[SCContentFilter alloc] initWithDisplay:disp excludingWindows:@[]];
                        logicalW = disp.width;
                        logicalH = disp.height;
                    }
                }

                if (filter != nil && logicalW > 1.0 && logicalH > 1.0) {
                    double scale = (filter.pointPixelScale > 0.5f) ? (double)filter.pointPixelScale : 2.0;
                    double pxW = round(logicalW * scale);
                    double pxH = round(logicalH * scale);
                    double maxEdge = 2560.0;
                    if (pxW > maxEdge || pxH > maxEdge) {
                        double ratio = maxEdge / MAX(pxW, pxH);
                        pxW = round(pxW * ratio);
                        pxH = round(pxH * ratio);
                    }
                    SCStreamConfiguration *cfg = [[SCStreamConfiguration alloc] init];
                    cfg.width = (size_t)MAX(2.0, pxW);
                    cfg.height = (size_t)MAX(2.0, pxH);
                    cfg.showsCursor = NO;
                    cfg.scalesToFit = YES;
                    if ([cfg respondsToSelector:@selector(setIgnoreShadowsSingleWindow:)]) {
                        @try { [cfg setValue:@YES forKey:@"ignoreShadowsSingleWindow"]; } @catch (NSException *ignored) {}
                    }
                    dispatch_semaphore_t semShot = dispatch_semaphore_create(0);
                    [SCScreenshotManager captureImageWithFilter:filter
                                                  configuration:cfg
                                              completionHandler:^(CGImageRef _Nullable img, NSError * _Nullable error) {
                        if (img != NULL && CGImageGetWidth(img) > 0) {
                            captured = CGImageRetain(img);
                            engineUsed = @"sck";
                        }
                        dispatch_semaphore_signal(semShot);
                    }];
                    dispatch_semaphore_wait(semShot, dispatch_time(DISPATCH_TIME_NOW, (int64_t)(3.0 * NSEC_PER_SEC)));
                }
            }
        }
    }

    // Legacy fallback inside OmniPilot.app (via dlsym so macOS 15+/26+ SDKs compile cleanly while macOS 13 still works)
    if (captured == NULL) {
        typedef CGImageRef (*CGWindowListCreateImageFn)(CGRect, CGWindowListOption, CGWindowID, CGWindowImageOption);
        CGWindowListCreateImageFn fn = (CGWindowListCreateImageFn)dlsym(RTLD_DEFAULT, "CGWindowListCreateImage");
        if (fn != NULL) {
            if ([mode isEqualToString:@"window"] && winId > 0) {
                CGRect r = (reqRect.size.width > 1.0 && reqRect.size.height > 1.0) ? reqRect : CGRectNull;
                captured = fn(r, kCGWindowListOptionIncludingWindow, winId, kCGWindowImageBoundsIgnoreFraming);
            } else {
                CGRect r = (reqRect.size.width > 1.0 && reqRect.size.height > 1.0) ? reqRect : CGDisplayBounds(CGMainDisplayID());
                captured = fn(r, kCGWindowListOptionOnScreenOnly, kCGNullWindowID, kCGWindowImageDefault);
            }
            engineUsed = @"quartz";
        }
    }

    if (captured == NULL || CGImageGetWidth(captured) == 0) {
        if (captured != NULL) CGImageRelease(captured);
        return @{@"ok": @NO, @"error": @"capture_empty"};
    }

    size_t wPx = CGImageGetWidth(captured);
    size_t hPx = CGImageGetHeight(captured);
    NSMutableData *pngData = [NSMutableData data];
    CGImageDestinationRef dest = CGImageDestinationCreateWithData((__bridge CFMutableDataRef)pngData, CFSTR("public.png"), 1, NULL);
    BOOL encoded = NO;
    if (dest != NULL) {
        CGImageDestinationAddImage(dest, captured, NULL);
        encoded = CGImageDestinationFinalize(dest);
        CFRelease(dest);
    }
    CGImageRelease(captured);
    if (!encoded || pngData.length == 0) {
        return @{@"ok": @NO, @"error": @"png_encode_failed"};
    }
    return @{
        @"ok": @YES,
        @"engine": engineUsed,
        @"width": @((NSUInteger)wPx),
        @"height": @((NSUInteger)hPx),
        @"png_b64": [pngData base64EncodedStringWithOptions:0]
    };
}

- (NSDictionary *)listWindowsViaHostBridge {
    CFArrayRef raw = CGWindowListCopyWindowInfo(kCGWindowListOptionOnScreenOnly | kCGWindowListExcludeDesktopElements, kCGNullWindowID);
    NSMutableArray *items = [NSMutableArray array];
    if (raw != NULL) {
        NSArray *arr = (__bridge NSArray *)raw;
        for (NSDictionary *w in arr) {
            NSDictionary *bd = [w[(id)kCGWindowBounds] isKindOfClass:[NSDictionary class]] ? w[(id)kCGWindowBounds] : @{};
            [items addObject:@{
                @"wid": @([w[(id)kCGWindowNumber] integerValue]),
                @"pid": @([w[(id)kCGWindowOwnerPID] integerValue]),
                @"layer": @([w[(id)kCGWindowLayer] integerValue]),
                @"alpha": @([w[(id)kCGWindowAlpha] doubleValue]),
                @"app": [w[(id)kCGWindowOwnerName] isKindOfClass:[NSString class]] ? w[(id)kCGWindowOwnerName] : @"",
                @"title": [w[(id)kCGWindowName] isKindOfClass:[NSString class]] ? w[(id)kCGWindowName] : @"",
                @"x": @([bd[@"X"] doubleValue]),
                @"y": @([bd[@"Y"] doubleValue]),
                @"w": @([bd[@"Width"] doubleValue]),
                @"h": @([bd[@"Height"] doubleValue])
            }];
        }
        CFRelease(raw);
    }
    return @{@"ok": @YES, @"windows": items};
}

- (void)handleHostBridgeClient:(int)cfd {
    int one = 1;
    setsockopt(cfd, SOL_SOCKET, SO_NOSIGPIPE, &one, sizeof(one));
    struct timeval tv;
    tv.tv_sec = 5;
    tv.tv_usec = 0;
    setsockopt(cfd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(cfd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    NSMutableData *buf = [NSMutableData data];
    char chunk[4096];
    ssize_t n = 0;
    while ((n = read(cfd, chunk, sizeof(chunk))) > 0) {
        [buf appendBytes:chunk length:(NSUInteger)n];
        if (memchr(chunk, '\n', (size_t)n) != NULL || buf.length > 65536) break;
    }

    NSDictionary *resp = @{@"ok": @NO, @"error": @"invalid_request"};
    if (buf.length > 0) {
        id parsed = [NSJSONSerialization JSONObjectWithData:buf options:0 error:nil];
        if ([parsed isKindOfClass:[NSDictionary class]]) {
            NSDictionary *req = (NSDictionary *)parsed;
            NSString *op = [req[@"op"] isKindOfClass:[NSString class]] ? req[@"op"] : @"";
            if ([op isEqualToString:@"ping"]) {
                BOOL appAx = AXIsProcessTrusted();
                BOOL appScr = NO;
                if (@available(macOS 10.15, *)) { appScr = CGPreflightScreenCaptureAccess(); }
                BOOL sckAvail = NO;
                if (@available(macOS 14.0, *)) { sckAvail = (NSClassFromString(@"SCScreenshotManager") != nil); }
                resp = @{
                    @"ok": @YES,
                    @"app_pid": @((int)getpid()),
                    @"app_ax": @(appAx),
                    @"app_scr": @(appScr),
                    @"sck_available": @(sckAvail)
                };
            } else if ([op isEqualToString:@"list-windows"]) {
                resp = [self listWindowsViaHostBridge];
            } else if ([op isEqualToString:@"capture"]) {
                CGWindowID wid = (CGWindowID)[req[@"window_id"] unsignedIntValue];
                CGRect r = CGRectMake([req[@"x"] doubleValue], [req[@"y"] doubleValue], [req[@"w"] doubleValue], [req[@"h"] doubleValue]);
                NSString *mode = [req[@"mode"] isKindOfClass:[NSString class]] ? req[@"mode"] : ((wid > 0) ? @"window" : @"screen");
                resp = [self captureViaHostBridgeForWindowId:wid rect:r mode:mode];
            } else {
                resp = @{@"ok": @NO, @"error": [NSString stringWithFormat:@"unsupported_op:%@", op]};
            }
        }
    }

    NSData *outData = [NSJSONSerialization dataWithJSONObject:resp options:0 error:nil];
    if (outData) {
        NSMutableData *wire = [outData mutableCopy];
        [wire appendBytes:"\n" length:1];
        omniWriteAllFD(cfd, (const uint8_t *)wire.bytes, wire.length);
    }
    close(cfd);
}

- (void)startHostCaptureBridge {
    NSString *path = [self hostBridgePath];
    const char *cpath = [path UTF8String];
    if (!cpath) return;
    unlink(cpath);
    int lfd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (lfd < 0) return;
    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    if (strlen(cpath) >= sizeof(addr.sun_path)) { close(lfd); return; }
    strncpy(addr.sun_path, cpath, sizeof(addr.sun_path) - 1);
    if (bind(lfd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        close(lfd);
        return;
    }
    chmod(cpath, 0600);
    if (listen(lfd, 16) != 0) {
        close(lfd);
        unlink(cpath);
        return;
    }
    self.hostBridgeFd = lfd;
    self.hostBridgeStopping = NO;
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        while (!self.hostBridgeStopping && self.hostBridgeFd >= 0) {
            int cfd = accept(self.hostBridgeFd, NULL, NULL);
            if (cfd < 0) {
                if (self.hostBridgeStopping) break;
                usleep(20000);
                continue;
            }
            dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
                @autoreleasepool {
                    [self handleHostBridgeClient:cfd];
                }
            });
        }
    });
}

- (void)stopHostCaptureBridge {
    self.hostBridgeStopping = YES;
    if (self.hostBridgeFd >= 0) {
        close(self.hostBridgeFd);
        self.hostBridgeFd = -1;
    }
    unlink([[self hostBridgePath] UTF8String]);
}

#pragma mark - JS Event Dispatch Helper

- (void)emitToJS:(NSString *)method payload:(id)obj {
    NSString *jsonStr = @"{}";
    @try {
        id safeObj = obj ?: @{};
        NSJSONWritingOptions opts = 0;
        if (@available(macOS 10.15, *)) {
            opts = NSJSONWritingFragmentsAllowed;
        }
        if ([NSJSONSerialization isValidJSONObject:safeObj] || opts == NSJSONWritingFragmentsAllowed) {
            NSError *err = nil;
            NSData *json = [NSJSONSerialization dataWithJSONObject:safeObj options:opts error:&err];
            if (json && !err) {
                jsonStr = [[NSString alloc] initWithData:json encoding:NSUTF8StringEncoding] ?: @"{}";
            }
        }
    } @catch (NSException *ex) {
        NSLog(@"OmniPilot emitToJS exception for %@: %@", method, ex);
    }
    NSString *js = [NSString stringWithFormat:@"window.__omniBridge && window.__omniBridge.%@(%@);", method, jsonStr];
    dispatch_async(dispatch_get_main_queue(), ^{
        [self.webView evaluateJavaScript:js completionHandler:nil];
    });
}

#pragma mark - Window, Vibrancy & Menu Bar Setup

- (NSImage *)roundedMaskImageWithRadius:(CGFloat)r {
    NSImage *maskImg = [NSImage imageWithSize:NSMakeSize(r * 2 + 2, r * 2 + 2) flipped:NO drawingHandler:^BOOL(NSRect dstRect) {
        [[NSColor blackColor] setFill];
        [[NSBezierPath bezierPathWithRoundedRect:dstRect xRadius:r yRadius:r] fill];
        return YES;
    }];
    maskImg.capInsets = NSEdgeInsetsMake(r, r, r, r);
    maskImg.resizingMode = NSImageResizingModeStretch;
    return maskImg;
}

- (void)setupMainMenu {
    NSMenu *mainMenu = [[NSMenu alloc] initWithTitle:@"MainMenu"];

    NSMenuItem *appItem = [[NSMenuItem alloc] initWithTitle:@"OmniPilot" action:nil keyEquivalent:@""];
    NSMenu *appMenu = [[NSMenu alloc] initWithTitle:@"OmniPilot"];
    [appMenu addItemWithTitle:@"隐藏 OmniPilot" action:@selector(hide:) keyEquivalent:@"h"];
    [appMenu addItem:[NSMenuItem separatorItem]];
    NSMenuItem *quitIt = [[NSMenuItem alloc] initWithTitle:@"退出 OmniPilot" action:@selector(menuQuit:) keyEquivalent:@"q"];
    quitIt.target = self;
    [appMenu addItem:quitIt];
    appItem.submenu = appMenu;
    [mainMenu addItem:appItem];

    NSMenuItem *editItem = [[NSMenuItem alloc] initWithTitle:@"编辑" action:nil keyEquivalent:@""];
    NSMenu *editMenu = [[NSMenu alloc] initWithTitle:@"编辑"];
    [editMenu addItemWithTitle:@"撤销" action:@selector(undo:) keyEquivalent:@"z"];
    NSMenuItem *redoIt = [[NSMenuItem alloc] initWithTitle:@"重做" action:@selector(redo:) keyEquivalent:@"Z"];
    redoIt.keyEquivalentModifierMask = NSEventModifierFlagCommand | NSEventModifierFlagShift;
    [editMenu addItem:redoIt];
    [editMenu addItem:[NSMenuItem separatorItem]];
    [editMenu addItemWithTitle:@"剪切" action:@selector(cut:) keyEquivalent:@"x"];
    [editMenu addItemWithTitle:@"拷贝" action:@selector(copy:) keyEquivalent:@"c"];
    [editMenu addItemWithTitle:@"粘贴" action:@selector(paste:) keyEquivalent:@"v"];
    [editMenu addItemWithTitle:@"全选" action:@selector(selectAll:) keyEquivalent:@"a"];
    editItem.submenu = editMenu;
    [mainMenu addItem:editItem];

    [NSApp setMainMenu:mainMenu];
}

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    signal(SIGPIPE, SIG_IGN);
    self.hostBridgeFd = -1;
    self.hostBridgeStopping = NO;
    [NSApp setActivationPolicy:NSApplicationActivationPolicyRegular];
    NSString *icPath = [[NSBundle mainBundle] pathForResource:@"AppIcon" ofType:@"icns"]
                    ?: [[NSBundle mainBundle] pathForResource:@"AppIcon" ofType:@"png"];
    if (icPath.length > 0) {
        NSImage *appIcon = [[NSImage alloc] initWithContentsOfFile:icPath];
        if (appIcon) [NSApp setApplicationIconImage:appIcon];
    }
    [self loadState];
    // Clear any stale active-run lock left behind by an abrupt crash/kill so voice wake starts cleanly in Standby mode
    [[NSFileManager defaultManager] removeItemAtPath:[self activeLockPath] error:nil];
    [self startHostCaptureBridge];
    [self setupMainMenu];
    [self setupMenuBar];
    [self setupGlassWebViewPanel];
    [self setupFloatingHudOverlays];
    [self.panel orderFrontRegardless];
}

- (void)applicationWillTerminate:(NSNotification *)notification {
    [self setHudPollingEnabled:NO];
    if (self.permWatchTimer) { [self.permWatchTimer invalidate]; self.permWatchTimer = nil; }
    if (self.statusBarWatchTimer) { [self.statusBarWatchTimer invalidate]; self.statusBarWatchTimer = nil; }
    [self hideFloatingHud];
    [self stopManagedDaemon];
    [self stopHostCaptureBridge];
    [[NSFileManager defaultManager] removeItemAtPath:[self activeLockPath] error:nil];
}

- (BOOL)applicationShouldHandleReopen:(NSApplication *)sender hasVisibleWindows:(BOOL)flag {
    [self.panel orderFrontRegardless];
    return YES;
}

- (void)setupMenuBar {
    self.statusItem = [[NSStatusBar systemStatusBar] statusItemWithLength:NSVariableStatusItemLength];
    NSStatusBarButton *btn = self.statusItem.button;
    if (@available(macOS 11.0, *)) {
        btn.image = [NSImage imageWithSystemSymbolName:@"scope" accessibilityDescription:@"Omni-UI-Pilot"];
    } else {
        btn.title = @"Omni";
    }
    NSMenu *menu = [[NSMenu alloc] initWithTitle:@"Omni-UI-Pilot"];
    [menu addItemWithTitle:@"显示 / 隐藏悬浮工作台" action:@selector(togglePanel:) keyEquivalent:@"o"];
    [menu addItemWithTitle:@"打开最近时间轴战报" action:@selector(menuOpenReport:) keyEquivalent:@"r"];
    [menu addItemWithTitle:@"紧急停止当前任务 (ABORT)" action:@selector(menuStop:) keyEquivalent:@"."];
    [menu addItem:[NSMenuItem separatorItem]];
    [menu addItemWithTitle:@"退出 Omni-UI-Pilot" action:@selector(menuQuit:) keyEquivalent:@"q"];
    for (NSMenuItem *it in menu.itemArray) {
        if (!it.isSeparatorItem) it.target = self;
    }
    self.statusItem.menu = menu;
    // Unified single menu-bar icon: hide `scope` when OmniJarvisHUD (`✦`) is alive, auto-restore as fallback if HUD exits.
    [self syncMenuBarVisibility];
    if (self.statusBarWatchTimer) [self.statusBarWatchTimer invalidate];
    self.statusBarWatchTimer = [NSTimer scheduledTimerWithTimeInterval:2.0
                                                                target:self
                                                              selector:@selector(syncMenuBarVisibility)
                                                              userInfo:nil
                                                               repeats:YES];
}

- (void)syncMenuBarVisibility {
    BOOL shouldShow = ![self isJarvisHudProcessAlive];
    if (@available(macOS 10.12, *)) {
        if (self.statusItem && self.statusItem.visible != shouldShow) {
            self.statusItem.visible = shouldShow;
        }
    } else if (self.statusItem.button) {
        self.statusItem.button.hidden = !shouldShow;
    }
}

- (void)setupGlassWebViewPanel {
    NSRect frame = NSMakeRect(0, 0, 680, 420);
    self.panel = [[NonActivatingGlassPanel alloc]
        initWithContentRect:frame
                  styleMask:(NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel)
                    backing:NSBackingStoreBuffered
                      defer:NO];
    self.panel.floatingPanel = NO;
    self.panel.hidesOnDeactivate = NO;
    self.panel.becomesKeyOnlyIfNeeded = YES;
    self.panel.level = NSNormalWindowLevel;
    self.panel.opaque = NO;
    self.panel.backgroundColor = [NSColor clearColor];
    self.panel.hasShadow = YES;
    self.panel.collectionBehavior = NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorFullScreenAuxiliary;

    self.glassView = [[NSVisualEffectView alloc] initWithFrame:frame];
    self.glassView.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    self.glassView.material = NSVisualEffectMaterialPopover;
    self.glassView.blendingMode = NSVisualEffectBlendingModeBehindWindow;
    self.glassView.state = NSVisualEffectStateActive;
    self.glassView.maskImage = [self roundedMaskImageWithRadius:18.0];

    WKWebViewConfiguration *cfg = [[WKWebViewConfiguration alloc] init];
    [cfg.userContentController addScriptMessageHandler:self name:@"omni"];
    self.webView = [[WKWebView alloc] initWithFrame:frame configuration:cfg];
    self.webView.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    self.webView.navigationDelegate = self;
    [self.webView setValue:@NO forKey:@"drawsBackground"];
    [self.glassView addSubview:self.webView];

    self.panel.contentView = self.glassView;

    NSScreen *scr = [NSScreen mainScreen];
    if (scr) {
        NSRect vf = scr.visibleFrame;
        NSPoint org = NSMakePoint(NSMidX(vf) - 340.0, NSMaxY(vf) - 468.0);
        [self.panel setFrameOrigin:org];
    }

    NSString *hotUiPath = [NSHomeDirectory() stringByAppendingPathComponent:@".local/share/omni-ui-pilot/ui/index.html"];
    NSString *uiPath = [[NSFileManager defaultManager] fileExistsAtPath:hotUiPath] ? hotUiPath : nil;
    if (!uiPath) {
        uiPath = [[NSBundle mainBundle] pathForResource:@"index" ofType:@"html" inDirectory:@"ui"];
    }
    if (!uiPath) {
        uiPath = [[self detectRepoRoot] stringByAppendingPathComponent:@"desktop/macos/ui/index.html"];
    }
    NSURL *fileURL = [NSURL fileURLWithPath:uiPath];
    [self.webView loadFileURL:fileURL allowingReadAccessToURL:[fileURL URLByDeletingLastPathComponent]];
}

#pragma mark - Skydive-Style Top Pilot Orb & Bottom Click-Through Subtitle HUD (0% Idle CPU)

- (NSString *)orbHudHTML {
    return @"<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'><style>"
           @"*{box-sizing:border-box;user-select:none;-webkit-user-select:none;margin:0;padding:0}"
           @"html,body{width:100%;height:100%;background:transparent;overflow:hidden;font-family:-apple-system,'PingFang SC',sans-serif}"
           @".wrap{width:100%;height:100%;display:flex;flex-direction:column;align-items:center;justify-content:flex-start;padding-top:4px;gap:6px}"
           @".orb-btn{width:46px;height:46px;border:none;background:transparent;cursor:pointer;position:relative;display:grid;place-items:center;outline:none}"
           @".orb-aura{position:absolute;inset:-4px;border-radius:50%;background:radial-gradient(circle,rgba(56,189,248,0.52) 0%,rgba(16,185,129,0.22) 48%,transparent 72%);filter:blur(5px);opacity:.85}"
           @".orb-core{width:38px;height:38px;border-radius:54% 46% 52% 48%/48% 54% 46% 52%;position:relative;"
           @"background:radial-gradient(circle at 34% 28%,#e0f2fe 0%,#60a5fa 26%,#2563eb 62%,#0f766e 100%);"
           @"box-shadow:inset 0 2px 6px rgba(255,255,255,0.68),inset 0 -5px 10px rgba(6,78,59,0.45),0 6px 18px rgba(37,99,235,0.45);"
           @"transition:transform .2s ease}"
           @"body.active .orb-core{animation:orbMorph 3.2s ease-in-out infinite}"
           @"body.active .orb-aura{animation:auraPulse 2.4s ease-in-out infinite}"
           @".orb-btn:hover .orb-core{transform:scale(1.07)}"
           @"@keyframes orbMorph{0%,100%{border-radius:56% 44% 52% 48%/48% 55% 45% 52%;transform:scale(1) rotate(0deg)}50%{border-radius:46% 54% 47% 53%/55% 46% 54% 45%;transform:scale(1.05) rotate(8deg)}}"
           @"@keyframes auraPulse{0%,100%{opacity:.72;transform:scale(1)}50%{opacity:1;transform:scale(1.12)}}"
           @"body.mode-office .orb-core{background:radial-gradient(circle at 34% 28%,#d1fae5 0%,#34d399 28%,#0ea5e9 68%,#1d4ed8 100%);box-shadow:inset 0 2px 6px rgba(255,255,255,0.65),0 6px 18px rgba(16,185,129,0.42)}"
           @".pill{display:inline-flex;align-items:center;gap:7px;max-width:308px;padding:4px 7px 4px 11px;border-radius:999px;"
           @"background:rgba(15,23,42,0.84);border:1px solid rgba(255,255,255,0.20);"
           @"box-shadow:0 8px 24px rgba(0,0,0,0.48),inset 0 1px 0 rgba(255,255,255,0.18);cursor:grab}"
           @".pill-dot{width:6px;height:6px;border-radius:50%;background:#38bdf8;flex-shrink:0}"
           @"body.mode-office .pill-dot{background:#34d399}"
           @"body.done .pill-dot{background:#10b981}"
           @".goal{color:#f8fafc;font-size:12px;font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:214px;letter-spacing:-0.01em}"
           @".round-tag{font-size:10px;font-weight:700;font-family:ui-monospace,Menlo,monospace;color:#7dd3fc;background:rgba(56,189,248,0.16);padding:1px 5px;border-radius:999px;flex-shrink:0}"
           @".stop-btn{width:19px;height:19px;border-radius:50%;border:none;background:rgba(255,255,255,0.18);color:#fff;font-size:11px;line-height:1;display:grid;place-items:center;cursor:pointer;flex-shrink:0;transition:background .15s}"
           @".stop-btn:hover{background:#f43f5e}"
           @"</style></head><body class='active mode-game'>"
           @"<div class='wrap'>"
           @"  <button class='orb-btn' id='orbBtn' title='点击展开 Omni-UI-Pilot 控制台'><span class='orb-aura'></span><span class='orb-core'></span></button>"
           @"  <div class='pill' id='pillBar'>"
           @"    <span class='pill-dot'></span>"
           @"    <span class='goal' id='goalTxt'>OmniPilot 运行中</span>"
           @"    <span class='round-tag' id='roundTxt' style='display:none'>R1</span>"
           @"    <button class='stop-btn' id='hudStopBtn' title='紧急停止任务 (ABORT)'>✕</button>"
           @"  </div>"
           @"</div>"
           @"<script>"
           @"const post=(a,p={})=>window.webkit&&window.webkit.messageHandlers&&window.webkit.messageHandlers.omni&&window.webkit.messageHandlers.omni.postMessage({action:a,...p});"
           @"document.getElementById('orbBtn').addEventListener('click',()=>post('hudExpand'));"
           @"document.getElementById('hudStopBtn').addEventListener('click',(e)=>{e.stopPropagation();post('hudStop');});"
           @"document.getElementById('pillBar').addEventListener('mousedown',(e)=>{if(e.target.closest('button'))return;post('startOrbDrag');});"
           @"window.__updateHud=(d)=>{"
           @"  if(!d)return;"
           @"  const g=String(d.goal||'OmniPilot 运行中').trim();"
           @"  document.getElementById('goalTxt').textContent=g||'OmniPilot 运行中';"
           @"  const r=Number(d.round||0);"
           @"  const rt=document.getElementById('roundTxt');"
           @"  if(r>0){rt.textContent='R'+r;rt.style.display='inline-block';}else{rt.style.display='none';}"
           @"  const active=d.active!==false;"
           @"  const mode=(d.mode==='game')?'mode-game':'mode-office';"
           @"  document.body.className=(active?'active ':'done ')+mode;"
           @"};"
           @"</script></body></html>";
}

- (NSString *)subtitleHudHTML {
    return @"<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'><style>"
           @"*{box-sizing:border-box;user-select:none;-webkit-user-select:none;margin:0;padding:0}"
           @"html,body{width:100%;height:100%;background:transparent;overflow:hidden;font-family:-apple-system,'PingFang SC','SF Pro Text',sans-serif}"
           @".stage{width:100%;height:100%;display:flex;align-items:center;justify-content:center;padding:6px 12px}"
           @".sub-pill{display:inline-flex;align-items:center;gap:10px;max-width:756px;padding:10px 18px;border-radius:13px;"
           @"background:rgba(10,14,22,0.90);border:1px solid rgba(255,255,255,0.18);"
           @"box-shadow:0 12px 32px rgba(0,0,0,0.56),inset 0 1px 0 rgba(255,255,255,0.15);"
           @"opacity:0;transform:translateY(6px);transition:opacity .2s ease,transform .2s ease}"
           @".sub-pill.show{opacity:1;transform:translateY(0)}"
           @".live-dot{width:8px;height:8px;border-radius:50%;background:#38bdf8;box-shadow:0 0 10px rgba(56,189,248,0.85);flex-shrink:0}"
           @"body.st-PASS .live-dot{background:#10b981;box-shadow:0 0 10px rgba(16,185,129,0.85)}"
           @"body.st-REVIEW .live-dot{background:#f59e0b;box-shadow:0 0 10px rgba(245,158,11,0.85)}"
           @"body.st-ERROR .live-dot,body.st-FAIL .live-dot{background:#f43f5e;box-shadow:0 0 10px rgba(244,63,94,0.85)}"
           @".step-chip{font-size:11px;font-weight:700;color:#7dd3fc;background:rgba(56,189,248,0.14);border:1px solid rgba(56,189,248,0.28);padding:2px 7px;border-radius:6px;white-space:nowrap;flex-shrink:0}"
           @".thought{color:#f8fafc;font-size:14px;font-weight:550;letter-spacing:0.01em;line-height:1.4;max-width:640px;display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;word-break:break-word;text-shadow:0 1px 2px rgba(0,0,0,0.5)}"
           @"</style></head><body class='st-RUN'>"
           @"<div class='stage'><div class='sub-pill' id='subPill'>"
           @"  <span class='live-dot'></span>"
           @"  <span class='step-chip' id='stepChip'>观察中</span>"
           @"  <span class='thought' id='thoughtTxt'>正在观察画面并规划下一步...</span>"
           @"</div></div>"
           @"<script>"
           @"window.__updateHud=(d)=>{"
           @"  if(!d)return;"
           @"  const txt=String(d.thought||'').trim();"
           @"  const step=String(d.step_label||'').trim();"
           @"  const st=String(d.status||'RUN').toUpperCase();"
           @"  document.body.className='st-'+st;"
           @"  const chip=document.getElementById('stepChip');"
           @"  if(step){chip.textContent=step;chip.style.display='inline-block';}else{chip.style.display='none';}"
           @"  const pill=document.getElementById('subPill');"
           @"  if(txt){document.getElementById('thoughtTxt').textContent=txt;pill.classList.add('show');}"
           @"  else{pill.classList.remove('show');}"
           @"};"
           @"</script></body></html>";
}

- (void)positionFloatingHudOverlays {
    NSScreen *scr = [NSScreen mainScreen];
    if (!scr) return;
    NSRect vf = scr.visibleFrame;
    if (self.orbPanel) {
        NSRect orbF = NSMakeRect(round(NSMidX(vf) - 165.0), round(NSMaxY(vf) - 102.0), 330.0, 94.0);
        [self.orbPanel setFrame:orbF display:YES];
    }
    if (self.subtitlePanel) {
        NSRect subF = NSMakeRect(round(NSMidX(vf) - 390.0), round(NSMinY(vf) + 18.0), 780.0, 84.0);
        [self.subtitlePanel setFrame:subF display:YES];
    }
}

- (void)setupFloatingHudOverlays {
    // 1. Top-Center Floating Pilot Orb + Goal Pill (clickable Orb=Expand, X=Emergency Stop)
    NSRect orbRect = NSMakeRect(0, 0, 330, 94);
    self.orbPanel = [[NonActivatingGlassPanel alloc]
        initWithContentRect:orbRect
                  styleMask:(NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel)
                    backing:NSBackingStoreBuffered
                      defer:NO];
    self.orbPanel.floatingPanel = YES;
    self.orbPanel.hidesOnDeactivate = NO;
    self.orbPanel.becomesKeyOnlyIfNeeded = YES;
    self.orbPanel.level = NSFloatingWindowLevel;
    self.orbPanel.opaque = NO;
    self.orbPanel.backgroundColor = [NSColor clearColor];
    self.orbPanel.hasShadow = NO;
    self.orbPanel.collectionBehavior = NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorFullScreenAuxiliary;

    WKWebViewConfiguration *orbCfg = [[WKWebViewConfiguration alloc] init];
    [orbCfg.userContentController addScriptMessageHandler:self name:@"omni"];
    self.orbWebView = [[WKWebView alloc] initWithFrame:orbRect configuration:orbCfg];
    self.orbWebView.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    self.orbWebView.navigationDelegate = self;
    [self.orbWebView setValue:@NO forKey:@"drawsBackground"];
    self.orbPanel.contentView = self.orbWebView;
    [self.orbWebView loadHTMLString:[self orbHudHTML] baseURL:nil];

    // 2. Bottom-Center Click-Through Live Strategy Subtitle Pill (ignoresMouseEvents = YES!)
    NSRect subRect = NSMakeRect(0, 0, 780, 84);
    self.subtitlePanel = [[NSPanel alloc]
        initWithContentRect:subRect
                  styleMask:(NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel)
                    backing:NSBackingStoreBuffered
                      defer:NO];
    self.subtitlePanel.floatingPanel = YES;
    self.subtitlePanel.hidesOnDeactivate = NO;
    self.subtitlePanel.ignoresMouseEvents = YES;
    self.subtitlePanel.level = NSFloatingWindowLevel;
    self.subtitlePanel.opaque = NO;
    self.subtitlePanel.backgroundColor = [NSColor clearColor];
    self.subtitlePanel.hasShadow = NO;
    self.subtitlePanel.collectionBehavior = NSWindowCollectionBehaviorCanJoinAllSpaces | NSWindowCollectionBehaviorFullScreenAuxiliary;

    WKWebViewConfiguration *subCfg = [[WKWebViewConfiguration alloc] init];
    self.subtitleWebView = [[WKWebView alloc] initWithFrame:subRect configuration:subCfg];
    self.subtitleWebView.autoresizingMask = NSViewWidthSizable | NSViewHeightSizable;
    self.subtitleWebView.navigationDelegate = self;
    [self.subtitleWebView setValue:@NO forKey:@"drawsBackground"];
    self.subtitlePanel.contentView = self.subtitleWebView;
    [self.subtitleWebView loadHTMLString:[self subtitleHudHTML] baseURL:nil];

    [self positionFloatingHudOverlays];
}

- (void)webView:(WKWebView *)webView didFinishNavigation:(WKNavigation *)navigation {
    if (webView == self.orbWebView) {
        self.orbWebReady = YES;
        if (self.pendingHudPayload) [self pushHudPayloadToOverlays:self.pendingHudPayload];
    } else if (webView == self.subtitleWebView) {
        self.subWebReady = YES;
        if (self.pendingHudPayload) [self pushHudPayloadToOverlays:self.pendingHudPayload];
    }
}

- (void)pushHudPayloadToOverlays:(NSDictionary *)payload {
    if (!payload) return;
    self.pendingHudPayload = payload;
    NSError *err = nil;
    NSData *json = [NSJSONSerialization dataWithJSONObject:payload options:0 error:&err];
    if (!json || err) return;
    NSString *jsonStr = [[NSString alloc] initWithData:json encoding:NSUTF8StringEncoding] ?: @"{}";
    NSString *js = [NSString stringWithFormat:@"window.__updateHud && window.__updateHud(%@);", jsonStr];
    dispatch_async(dispatch_get_main_queue(), ^{
        if (self.orbWebReady) [self.orbWebView evaluateJavaScript:js completionHandler:nil];
        if (self.subWebReady) [self.subtitleWebView evaluateJavaScript:js completionHandler:nil];
    });
}

- (void)showFloatingHudWithGoal:(NSString *)goal mode:(NSString *)mode thought:(NSString *)thought collapseMain:(BOOL)collapseMain {
    dispatch_async(dispatch_get_main_queue(), ^{
        self.hudHideGen += 1;
        [self positionFloatingHudOverlays];
        NSDictionary *initHud = @{
            @"active": @YES,
            @"goal": goal ?: @"OmniPilot 运行中",
            @"thought": thought ?: @"正在观察画面并规划下一步...",
            @"step_label": ([mode isEqualToString:@"game"] ? @"伴玩启动" : @"观察中"),
            @"mode": mode ?: @"office",
            @"round": @0,
            @"status": @"RUN"
        };
        [self pushHudPayloadToOverlays:initHud];
        if (collapseMain) {
            // Never overlap the floating top orb onto the expanded main command bar, and yield frontmost app ownership!
            [self.panel orderOut:nil];
            [self.orbPanel orderFrontRegardless];
            [NSApp deactivate];
        } else if (!self.panel.isVisible) {
            [self.orbPanel orderFrontRegardless];
        } else {
            [self.orbPanel orderOut:nil];
        }
        [self.subtitlePanel orderFrontRegardless];
    });
}

- (void)hideFloatingHud {
    dispatch_async(dispatch_get_main_queue(), ^{
        self.hudHideGen += 1;
        [self.orbPanel orderOut:nil];
        [self.subtitlePanel orderOut:nil];
    });
}

- (void)scheduleAutoHideHudAfter:(NSTimeInterval)delaySec {
    dispatch_async(dispatch_get_main_queue(), ^{
        self.hudHideGen += 1;
        NSUInteger expectedGen = self.hudHideGen;
        dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(delaySec * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
            if (self.hudHideGen == expectedGen && !self.isRunActive) {
                [self.orbPanel orderOut:nil];
                [self.subtitlePanel orderOut:nil];
            }
        });
    });
}

- (void)setHudPollingEnabled:(BOOL)enabled {
    dispatch_async(dispatch_get_main_queue(), ^{
        if (enabled) {
            if (!self.hudPollTimer) {
                self.hudPollTimer = [NSTimer scheduledTimerWithTimeInterval:0.25
                                                                     target:self
                                                                   selector:@selector(pollPilotHud)
                                                                   userInfo:nil
                                                                    repeats:YES];
            }
        } else {
            if (self.hudPollTimer) {
                [self.hudPollTimer invalidate];
                self.hudPollTimer = nil;
            }
        }
    });
}

- (void)pollPilotHud {
    NSData *d = [NSData dataWithContentsOfFile:[self pilotHudPath]];
    if (d.length == 0) return;
    id obj = [NSJSONSerialization JSONObjectWithData:d options:0 error:nil];
    if (![obj isKindOfClass:[NSDictionary class]]) return;
    NSDictionary *hud = (NSDictionary *)obj;
    long long seq = [hud[@"seq"] longLongValue];
    if (seq > 0 && seq == self.lastHudSeq) return;
    self.lastHudSeq = seq;
    [self pushHudPayloadToOverlays:hud];
    [self emitToJS:@"onHudThought" payload:hud];
}

#pragma mark - Subprocess & Async Helpers

- (void)runQuickCLISplit:(NSArray<NSString *> *)subArgs completion:(void (^)(NSString *out, NSString *err, int code))cb {
    NSString *py = self.settings[@"python_bin"] ?: @"/usr/bin/python3";
    NSString *wb = self.settings[@"workbench_script"] ?: @"";
    if (![[NSFileManager defaultManager] fileExistsAtPath:wb]) {
        if (cb) cb(@"", @"workbench.py not found", 1);
        return;
    }
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
        NSTask *t = [[NSTask alloc] init];
        t.executableURL = [NSURL fileURLWithPath:py];
        NSMutableDictionary *env = [NSMutableDictionary dictionaryWithDictionary:[[NSProcessInfo processInfo] environment]];
        env[@"OMNI_HOST_CAPTURE_SOCK"] = [self hostBridgePath];
        t.environment = env;
        NSMutableArray *a = [@[@"-B", wb] mutableCopy];
        [a addObjectsFromArray:subArgs];
        t.arguments = a;
        NSPipe *outP = [NSPipe pipe];
        NSPipe *errP = [NSPipe pipe];
        t.standardOutput = outP;
        t.standardError = errP;
        if ([t launchAndReturnError:nil]) {
            [t waitUntilExit];
            NSData *od = [[outP fileHandleForReading] readDataToEndOfFile];
            NSData *ed = [[errP fileHandleForReading] readDataToEndOfFile];
            NSString *os = [[NSString alloc] initWithData:od encoding:NSUTF8StringEncoding] ?: @"";
            NSString *es = [[NSString alloc] initWithData:ed encoding:NSUTF8StringEncoding] ?: @"";
            if (cb) cb(os, es, t.terminationStatus);
        } else {
            if (cb) cb(@"", @"launch failed", 1);
        }
    });
}

- (NSDictionary *)parseJSONObjectFromOutput:(NSString *)raw {
    if (!raw || raw.length == 0) return nil;
    NSData *d = [raw dataUsingEncoding:NSUTF8StringEncoding];
    id parsed = d ? [NSJSONSerialization JSONObjectWithData:d options:0 error:nil] : nil;
    if ([parsed isKindOfClass:[NSDictionary class]]) return (NSDictionary *)parsed;
    NSRange brace = [raw rangeOfString:@"{"];
    if (brace.location != NSNotFound) {
        NSData *slice = [[raw substringFromIndex:brace.location] dataUsingEncoding:NSUTF8StringEncoding];
        id p2 = slice ? [NSJSONSerialization JSONObjectWithData:slice options:0 error:nil] : nil;
        if ([p2 isKindOfClass:[NSDictionary class]]) return (NSDictionary *)p2;
    }
    return nil;
}

- (void)runQuickCLI:(NSArray<NSString *> *)subArgs completion:(void (^)(NSString *out, int code))cb {
    [self runQuickCLISplit:subArgs completion:^(NSString *out, NSString *err, int code) {
        NSString *merged = out.length > 0 ? (err.length > 0 ? [NSString stringWithFormat:@"%@\n%@", out, err] : out) : (err ?: @"");
        if (cb) cb(merged, code);
    }];
}

- (void)stopManagedDaemon {
    [self sendWarmDaemonRPC:@{@"op": @"shutdown"} timeoutSec:2];
    if (self.daemonTask && self.daemonTask.isRunning) {
        [self.daemonTask terminate];
    }
    self.daemonTask = nil;
}

- (BOOL)ensureManagedWarmDaemon {
    NSDictionary *pre = [self sendWarmDaemonRPC:@{@"op": @"ping"} timeoutSec:2];
    BOOL healthyCap = pre && [pre[@"ok"] boolValue]
        && [pre[@"supports_copilot"] boolValue]
        && [pre[@"supports_learn_lexicon"] boolValue]
        && [pre[@"supports_v21_host"] boolValue]
        && [pre[@"supports_test_model"] boolValue]
        && [pre[@"supports_list_models"] boolValue]
        && [pre[@"supports_game_hud"] boolValue];
    if (healthyCap) {
        // Also check if existing daemon actually has TCC permissions when our app has them (or if it's our direct child)
        NSDictionary *docPre = [self sendWarmDaemonRPC:@{@"op": @"doctor", @"platform": @"macos"} timeoutSec:4];
        BOOL dAx = docPre && [docPre[@"accessibility_authorized"] boolValue];
        BOOL dScr = docPre && [docPre[@"screen_recording_authorized"] boolValue];
        BOOL dAuth = dAx && dScr;
        BOOL appAx = AXIsProcessTrusted();
        BOOL appScr = NO;
        if (@available(macOS 10.15, *)) { appScr = CGPreflightScreenCaptureAccess(); }
        BOOL isOurChild = (self.daemonTask && self.daemonTask.isRunning && [pre[@"pid"] intValue] == self.daemonTask.processIdentifier);
        BOOL staleMissingScr = (appScr && !dScr);
        BOOL staleMissingAx = (appAx && !dAx);
        // Keep existing authorized daemon, OR our own child unless app gained TCC that child still misses
        if (dAuth || (isOurChild && !staleMissingScr && !staleMissingAx)) {
            return YES;
        }
        // Existing detached/stale daemon lacks TCC — restart it as our direct managed child NSTask with host bridge env!
        [self stopManagedDaemon];
        [NSThread sleepForTimeInterval:0.25];
    } else if (pre && [pre[@"ok"] boolValue]) {
        [self stopManagedDaemon];
        [NSThread sleepForTimeInterval:0.25];
    }

    NSString *py = self.settings[@"python_bin"] ?: [self detectPythonBin];
    NSString *dScript = [self daemonScriptPath];
    if (![[NSFileManager defaultManager] fileExistsAtPath:dScript]) return NO;

    // Launch omni_daemon.py DIRECTLY as a child NSTask of OmniPilot.app (NO start_new_session=True!)
    // and export OMNI_HOST_CAPTURE_SOCK so macOS 14-26.5 Tahoe can always capture via OmniPilot.app ScreenCaptureKit!
    NSTask *dt = [[NSTask alloc] init];
    dt.executableURL = [NSURL fileURLWithPath:py];
    NSMutableDictionary *dEnv = [NSMutableDictionary dictionaryWithDictionary:[[NSProcessInfo processInfo] environment]];
    dEnv[@"OMNI_HOST_CAPTURE_SOCK"] = [self hostBridgePath];
    dt.environment = dEnv;
    dt.arguments = @[
        @"-B", dScript,
        @"--serve",
        @"--socket", [self socketPath],
        @"--pid-file", [self daemonPidPath],
        @"--idle-timeout-sec", @"1800"
    ];
    dt.standardOutput = [NSFileHandle fileHandleWithNullDevice];
    dt.standardError = [NSFileHandle fileHandleWithNullDevice];
    NSError *err = nil;
    if (![dt launchAndReturnError:&err]) {
        NSLog(@"OmniPilot failed to launch direct warm daemon: %@", err);
        return NO;
    }
    self.daemonTask = dt;
    for (int i = 0; i < 40; i++) {
        [NSThread sleepForTimeInterval:0.08];
        NSDictionary *p = [self sendWarmDaemonRPC:@{@"op": @"ping"} timeoutSec:1];
        if (p && [p[@"ok"] boolValue]) return YES;
    }
    return NO;
}

- (void)warmDaemonAndDoctor {
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
        [self ensureManagedWarmDaemon];
        NSTimeInterval t0 = [[NSDate date] timeIntervalSince1970];
        NSDictionary *pong = [self sendWarmDaemonRPC:@{@"op": @"ping"} timeoutSec:3];
        double rtt = ([[NSDate date] timeIntervalSince1970] - t0) * 1000.0;
        BOOL ok = [pong[@"ok"] boolValue];
        [self emitToJS:@"onDaemonReady" payload:@{@"ok": @(ok), @"rtt_ms": @((double)round(rtt * 10.0) / 10.0)}];
        if (ok) {
            NSDictionary *hi = [self sendWarmDaemonRPC:@{@"op": @"host-info"} timeoutSec:4];
            if (hi && [hi[@"ok"] boolValue]) {
                [self emitToJS:@"onHostInfo" payload:hi];
            }
            NSDictionary *wl = [self sendWarmDaemonRPC:@{@"op": @"list-windows", @"platform": @"macos"} timeoutSec:4];
            if (wl && [wl[@"windows"] isKindOfClass:[NSArray class]]) {
                [self emitToJS:@"onWindowList" payload:wl[@"windows"]];
            }
        }
        [self runDoctorProbe];
    });
}

- (void)runDoctorProbe {
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
        BOOL appAx = AXIsProcessTrusted();
        BOOL appScr = NO;
        if (@available(macOS 10.15, *)) {
            appScr = CGPreflightScreenCaptureAccess();
        }
        NSDictionary *pong = [self sendWarmDaemonRPC:@{@"op": @"ping"} timeoutSec:2];
        if (!pong || ![pong[@"ok"] boolValue]) {
            [self ensureManagedWarmDaemon];
            pong = [self sendWarmDaemonRPC:@{@"op": @"ping"} timeoutSec:2];
        }
        BOOL dOk = [pong[@"ok"] boolValue];
        NSDictionary *doc = dOk ? [self sendWarmDaemonRPC:@{@"op": @"doctor", @"platform": @"macos"} timeoutSec:6] : nil;
        [self runQuickCLI:@[@"voice-daemon", @"status"] completion:^(NSString *vOut, int vCode) {
            BOOL vRun = [vOut containsString:@"\"running\": true"];
            [self emitToJS:@"onVoiceStatus" payload:@(vRun)];
            [self setVoicePollingEnabled:vRun];
            NSMutableDictionary *merged = [NSMutableDictionary dictionary];
            if (doc) [merged addEntriesFromDictionary:doc];
            merged[@"app_ax_authorized"] = @(appAx);
            merged[@"app_scr_authorized"] = @(appScr);
            merged[@"daemon_running"] = @(dOk);
            BOOL isDirectChild = (self.daemonTask != nil && self.daemonTask.isRunning && [pong[@"pid"] intValue] == self.daemonTask.processIdentifier);
            merged[@"daemon_detail"] = dOk
                ? [NSString stringWithFormat:@"PID %@ · 0.0%% 空闲 CPU · 热池已就绪 (App直管=%@ · App权限 AX:%d/SCR:%d)",
                   pong[@"pid"] ?: @"", isDirectChild ? @"是" : @"复用", appAx ? 1 : 0, appScr ? 1 : 0]
                : @"未启动 (点击重启热引擎)";
            merged[@"voice_running"] = @(vRun);
            NSData *diagData = [NSJSONSerialization dataWithJSONObject:@{
                @"app_pid": @((int)getpid()),
                @"app_ax": @(appAx),
                @"app_scr": @(appScr),
                @"daemon_pid": pong[@"pid"] ?: @0,
                @"daemon_ax": @([doc[@"accessibility_authorized"] boolValue]),
                @"daemon_scr": @([doc[@"screen_recording_authorized"] boolValue]),
                @"daemon_direct_child": @(isDirectChild)
            } options:NSJSONWritingPrettyPrinted error:nil];
            if (diagData) {
                [diagData writeToFile:[[self voiceCacheDir] stringByAppendingPathComponent:@"app_tcc_status.json"] atomically:YES];
            }
            self.lastKnownAppAx = appAx;
            self.lastKnownAppScr = appScr;
            [self updatePermissionWatcherForAx:appAx scr:appScr];
            [self emitToJS:@"onDoctorResult" payload:merged];
        }];
    });
}

- (void)updatePermissionWatcherForAx:(BOOL)appAx scr:(BOOL)appScr {
    dispatch_async(dispatch_get_main_queue(), ^{
        if (appAx && appScr) {
            if (self.permWatchTimer) {
                [self.permWatchTimer invalidate];
                self.permWatchTimer = nil;
            }
        } else if (!self.permWatchTimer) {
            self.permWatchTimer = [NSTimer scheduledTimerWithTimeInterval:1.5
                                                                   target:self
                                                                 selector:@selector(pollPermissionChange)
                                                                 userInfo:nil
                                                                  repeats:YES];
        }
    });
}

- (void)pollPermissionChange {
    BOOL curAx = AXIsProcessTrusted();
    BOOL curScr = NO;
    if (@available(macOS 10.15, *)) { curScr = CGPreflightScreenCaptureAccess(); }
    if (curAx != self.lastKnownAppAx || curScr != self.lastKnownAppScr) {
        self.lastKnownAppAx = curAx;
        self.lastKnownAppScr = curScr;
        // Restart direct child warm daemon so it immediately inherits the newly granted TCC capability!
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
            [self stopManagedDaemon];
            [NSThread sleepForTimeInterval:0.2];
            [self warmDaemonAndDoctor];
        });
    }
}

#pragma mark - Run Engine (Warm AF_UNIX Fast-Path + CLI Fallback)

- (void)executeRunRequest:(NSDictionary *)req {
    NSString *input = [(req[@"input"] ?: @"") stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (input.length == 0) return;

    NSString *plat = req[@"platform"] ?: @"macos";
    NSString *app = req[@"app"] ?: @"";
    BOOL bg = [req[@"background_mode"] boolValue];
    BOOL atomic = [req[@"atomic_restore"] boolValue];
    BOOL teach = [req[@"teach_mode"] boolValue];
    NSString *sceneMode = [(req[@"scene_mode"] ?: self.settings[@"scene_mode"] ?: @"office") lowercaseString];
    if (![sceneMode isEqualToString:@"game"]) sceneMode = @"office";
    BOOL isGame = [sceneMode isEqualToString:@"game"];
    if (isGame) bg = NO;
    BOOL showHud = isGame || (req[@"hud_orb"] != nil ? [req[@"hud_orb"] boolValue] : (self.settings[@"hud_orb"] != nil ? [self.settings[@"hud_orb"] boolValue] : YES));
    NSString *authActions = req[@"human_authorized_actions"] ?: @"";
    NSString *permMode = req[@"permission_mode"] ?: self.settings[@"permission_mode"] ?: @"standard";
    NSString *outDir = [NSString stringWithFormat:@"/tmp/omni_bar_run_%ld", (long)[[NSDate date] timeIntervalSince1970]];
    BOOL isRecipe = [input hasSuffix:@".json"] && [[NSFileManager defaultManager] fileExistsAtPath:input];

    NSString *customLabel = req[@"running_label"];
    NSString *defLabel = isGame ? @"🎮 伴玩巡航中 (点顶部浮球 ✕ 随时急停)..." : (bg ? @"后台无感执行中..." : @"前台执行中...");
    [self emitToJS:@"setRunning" payload:@{@"running": @YES, @"label": (customLabel.length > 0 ? customLabel : defLabel)}];
    self.isRunActive = YES;
    [@"1" writeToFile:[self activeLockPath] atomically:YES encoding:NSUTF8StringEncoding error:nil];
    if (showHud) {
        self.lastHudSeq = 0;
        // Auto-tuck the main command bar whenever HUD orb is ON so top orb NEVER overlaps the main bar header (Skydive UX!)
        [self showFloatingHudWithGoal:input mode:sceneMode thought:(isGame ? @"正在观察局势，准备规划下一步操作..." : @"正在观察目标画面并规划动作...") collapseMain:YES];
        [self setHudPollingEnabled:YES];
    }

    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        void (^clearRunLock)(void) = ^{
            self.isRunActive = NO;
            [self setHudPollingEnabled:NO];
            [[NSFileManager defaultManager] removeItemAtPath:[self activeLockPath] error:nil];
        };
        NSDateFormatter *df = [[NSDateFormatter alloc] init];
        df.dateFormat = @"HH:mm:ss";
        NSString *nowStr = [df stringFromDate:[NSDate date]];

        // Fast-Path: AF_UNIX Warm Daemon for macOS recipes AND natural-language copilot (0 cold start + inherits authorized TCC session!)
        if ([plat isEqualToString:@"macos"]) {
            if (isRecipe) {
                NSMutableDictionary *rpc = [@{
                    @"op": @"run-recipe",
                    @"platform": plat,
                    @"recipe": input,
                    @"out_dir": outDir,
                    @"background_mode": @(bg),
                    @"atomic_restore": @(atomic),
                    @"teach_mode": @(teach),
                    @"steer_file": [self steerPath]
                } mutableCopy];
                if (app.length > 0) rpc[@"app"] = app;
                if (authActions.length > 0) rpc[@"human_authorized_actions"] = authActions;
                if (permMode.length > 0) rpc[@"permission_mode"] = permMode;
                NSString *kbDir = [(self.settings[@"kb_dir"] ?: @"") stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
                if (kbDir.length > 0) rpc[@"kb_dir"] = kbDir;

                NSDictionary *resp = [self sendWarmDaemonRPC:rpc timeoutSec:60];
                if (resp == nil) {
                    if ([self ensureManagedWarmDaemon]) {
                        resp = [self sendWarmDaemonRPC:rpc timeoutSec:60];
                    }
                }
                if (resp != nil) {
                    clearRunLock();
                    [self finalizeRunDict:resp input:input platform:plat timeStr:nowStr retryPayload:req];
                    return;
                }
            } else {
                NSMutableDictionary *rpc = [@{
                    @"op": @"copilot",
                    @"platform": plat,
                    @"goal": input,
                    @"backend": self.settings[@"backend"] ?: @"openai_compat",
                    @"endpoint": self.settings[@"endpoint"] ?: @"",
                    @"model": self.settings[@"model"] ?: @"",
                    @"api_key_env": self.settings[@"api_key_env"] ?: @"OPENAI_API_KEY",
                    @"text_only_ocr": @([self.settings[@"text_only_ocr"] boolValue]),
                    @"stream_lines": @YES,
                    @"background_mode": @(bg),
                    @"atomic_restore": @(atomic),
                    @"teach_mode": @(teach),
                    @"scene_mode": sceneMode,
                    @"max_rounds": @(isGame ? 40 : 12),
                    @"hud_file": [self pilotHudPath],
                    @"steer_file": [self steerPath]
                } mutableCopy];
                if (app.length > 0) rpc[@"app"] = app;
                if (authActions.length > 0) rpc[@"human_authorized_actions"] = authActions;
                if (permMode.length > 0) rpc[@"permission_mode"] = permMode;
                NSString *kbDir = [(self.settings[@"kb_dir"] ?: @"") stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
                if (kbDir.length > 0) rpc[@"kb_dir"] = kbDir;

                NSDictionary *resp = [self sendWarmDaemonRPC:rpc timeoutSec:(isGame ? 320 : 120)];
                if (resp == nil) {
                    if ([self ensureManagedWarmDaemon]) {
                        resp = [self sendWarmDaemonRPC:rpc timeoutSec:(isGame ? 320 : 120)];
                    }
                }
                if (resp != nil && ![resp[@"error"] isEqualToString:@"unsupported_op:copilot"]) {
                    clearRunLock();
                    [self finalizeRunDict:resp input:input platform:plat timeStr:nowStr retryPayload:req];
                    return;
                }
            }
        }

        // Standard CLI execution (supports remote Win SSH / Linux / HarmonyOS / Web / Copilot streaming)
        NSString *py = self.settings[@"python_bin"] ?: @"/usr/bin/python3";
        NSString *wb = self.settings[@"workbench_script"] ?: @"";
        NSMutableArray<NSString *> *args = [@[@"-B", wb, @"--platform", plat] mutableCopy];
        if (bg) [args addObject:@"--background-mode"];
        if (atomic) [args addObject:@"--atomic-restore"];
        NSString *sshT = req[@"ssh_target"] ?: @"";
        if (sshT.length > 0) {
            [args addObjectsFromArray:@[@"--ssh-target", sshT, @"--ssh-port", [NSString stringWithFormat:@"%@", req[@"ssh_port"] ?: @22]]];
            NSString *credId = req[@"ssh_cred_id"] ?: req[@"active_remote_id"] ?: @"";
            NSString *authMode = req[@"ssh_auth_mode"] ?: @"";
            NSString *keyPath = req[@"ssh_key_path"] ?: @"";
            if (credId.length > 0) [args addObjectsFromArray:@[@"--ssh-cred-id", credId]];
            if (authMode.length > 0) [args addObjectsFromArray:@[@"--ssh-auth-mode", authMode]];
            if (keyPath.length > 0) [args addObjectsFromArray:@[@"--ssh-key-path", keyPath]];
        }
        NSString *hSer = req[@"harmony_serial"] ?: @"";
        if (hSer.length > 0) {
            [args addObjectsFromArray:@[@"--harmony-serial", hSer]];
        }
        NSString *aSer = req[@"android_serial"] ?: @"";
        if (aSer.length > 0) {
            [args addObjectsFromArray:@[@"--android-serial", aSer]];
        }
        NSString *iUdid = req[@"ios_udid"] ?: @"";
        if (iUdid.length > 0) {
            [args addObjectsFromArray:@[@"--ios-udid", iUdid]];
        }
        NSString *wdaUrl = req[@"wda_url"] ?: @"";
        if (wdaUrl.length > 0) {
            [args addObjectsFromArray:@[@"--wda-url", wdaUrl]];
        }

        if (isRecipe) {
            [args addObjectsFromArray:@[@"run-recipe", @"--recipe", input, @"--out-dir", outDir, @"--steer-file", [self steerPath]]];
            if (authActions.length > 0) [args addObjectsFromArray:@[@"--human-authorized-actions", authActions]];
            if (permMode.length > 0) [args addObjectsFromArray:@[@"--permission-mode", permMode]];
        } else {
            [args addObjectsFromArray:@[
                @"copilot",
                @"--goal", input,
                @"--backend", self.settings[@"backend"] ?: @"openai_compat",
                @"--endpoint", self.settings[@"endpoint"] ?: @"",
                @"--model", self.settings[@"model"] ?: @"",
                @"--api-key-env", self.settings[@"api_key_env"] ?: @"OPENAI_API_KEY",
                @"--stream-lines",
                @"--scene-mode", sceneMode,
                @"--hud-file", [self pilotHudPath],
                @"--steer-file", [self steerPath]
            ]];
            if (authActions.length > 0) [args addObjectsFromArray:@[@"--human-authorized-actions", authActions]];
            if (permMode.length > 0) [args addObjectsFromArray:@[@"--permission-mode", permMode]];
            if ([self.settings[@"text_only_ocr"] boolValue]) [args addObject:@"--text-only-ocr"];
        }
        if (app.length > 0) [args addObjectsFromArray:@[@"--app", app]];
        if (teach) [args addObject:@"--teach-mode"];

        NSTask *task = [[NSTask alloc] init];
        task.executableURL = [NSURL fileURLWithPath:py];
        task.arguments = args;
        NSPipe *outPipe = [NSPipe pipe];
        NSPipe *errPipe = [NSPipe pipe];
        task.standardOutput = outPipe;
        task.standardError = errPipe;
        self.activeTask = task;

        NSError *err = nil;
        if (![task launchAndReturnError:&err]) {
            self.activeTask = nil;
            clearRunLock();
            [self emitToJS:@"onRunResult" payload:@{@"status": @"ERROR", @"summary": err.localizedDescription ?: @"launch failed"}];
            return;
        }
        [task waitUntilExit];
        self.activeTask = nil;
        clearRunLock();
        NSData *outData = [[outPipe fileHandleForReading] readDataToEndOfFile];
        NSData *errData = [[errPipe fileHandleForReading] readDataToEndOfFile];
        id parsed = [NSJSONSerialization JSONObjectWithData:outData options:0 error:nil];
        if (![parsed isKindOfClass:[NSDictionary class]]) {
            NSString *rawOut = [[NSString alloc] initWithData:outData encoding:NSUTF8StringEncoding] ?: @"";
            NSRange firstBrace = [rawOut rangeOfString:@"{"];
            if (firstBrace.location != NSNotFound) {
                NSData *slice = [[rawOut substringFromIndex:firstBrace.location] dataUsingEncoding:NSUTF8StringEncoding];
                parsed = [NSJSONSerialization JSONObjectWithData:slice options:0 error:nil];
            }
        }
        if ([parsed isKindOfClass:[NSDictionary class]]) {
            [self finalizeRunDict:(NSDictionary *)parsed input:input platform:plat timeStr:nowStr retryPayload:req];
        } else {
            NSString *rawErr = [[NSString alloc] initWithData:errData encoding:NSUTF8StringEncoding] ?: @"";
            NSString *rawOut = [[NSString alloc] initWithData:outData encoding:NSUTF8StringEncoding] ?: @"";
            NSString *raw = rawErr.length > 0 ? rawErr : rawOut;
            NSArray *lines = [raw componentsSeparatedByCharactersInSet:[NSCharacterSet newlineCharacterSet]];
            NSString *tail = @"执行结束";
            for (NSInteger i = (NSInteger)lines.count - 1; i >= 0; i--) {
                NSString *ln = [lines[i] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
                if (ln.length > 0) { tail = ln; break; }
            }
            [self emitToJS:@"onRunResult" payload:@{
                @"status": (task.terminationStatus == 0 ? @"PASS" : @"FAIL"),
                @"summary": tail,
                @"duration_ms": @0
            }];
        }
    });
}

- (void)finalizeRunDict:(NSDictionary *)resp input:(NSString *)input platform:(NSString *)plat timeStr:(NSString *)timeStr retryPayload:(NSDictionary *)req {
    [self refreshLastReportPath];
    NSString *status = resp[@"status"] ?: ([resp[@"ok"] boolValue] ? @"PASS" : @"ERROR");
    NSString *reason = resp[@"verdict_reason"] ?: resp[@"reason"] ?: resp[@"error"] ?: @"";
    double dur = [resp[@"duration_ms"] doubleValue] ?: [resp[@"daemon_dispatch_ms"] doubleValue];
    NSString *repPath = @"";
    NSDictionary *ev = [resp[@"evidence"] isKindOfClass:[NSDictionary class]] ? resp[@"evidence"] : @{};
    NSString *repUri = ev[@"replay_html"];
    if ([repUri isKindOfClass:[NSString class]] && [repUri hasPrefix:@"file://"]) {
        repPath = [repUri substringFromIndex:7];
        self.lastReportPath = repPath;
    }

    BOOL isRecipePath = [input isKindOfClass:[NSString class]] && [[input lowercaseString] hasSuffix:@".json"];
    NSString *fallbackTitle = isRecipePath ? [input lastPathComponent] : input;
    NSDictionary *histEntry = @{
        @"status": status,
        @"title": resp[@"recipe"] ?: fallbackTitle ?: @"",
        @"reason": reason ?: @"",
        @"platform": plat,
        @"duration_ms": @(dur),
        @"time": timeStr,
        @"report_path": repPath
    };
    dispatch_async(dispatch_get_main_queue(), ^{
        [self appendHistoryEntry:histEntry];
        NSMutableDictionary *out = [@{
            @"status": status,
            @"verdict_reason": reason,
            @"resolved_app": resp[@"resolved_app"] ?: @"",
            @"summary": [NSString stringWithFormat:@"%@ · %.0fms · %@", status, dur, reason],
            @"duration_ms": @(dur),
            @"six_clocks_ms": resp[@"six_clocks_ms"] ?: @{},
            @"report_path": repPath,
            @"history": self.history,
            @"retry_payload": req
        } mutableCopy];
        for (NSString *field in @[@"executed_step_count", @"total_step_count", @"pending_group_title"]) {
            if (resp[field] && resp[field] != [NSNull null]) out[field] = resp[field];
        }
        [self emitToJS:@"onRunResult" payload:out];
        // On REVIEW / ERROR (e.g., safety approval or permission needed), bring the main bar back cleanly & hide top orb so they NEVER overlap!
        if (![status isEqualToString:@"PASS"] && !self.panel.isVisible) {
            [self.orbPanel orderOut:nil];
            [self.panel orderFrontRegardless];
        }
        if (self.orbPanel.isVisible || self.subtitlePanel.isVisible) {
            NSString *finalThought = [resp[@"last_thought"] isKindOfClass:[NSString class]] && [resp[@"last_thought"] length] > 0
                ? resp[@"last_thought"]
                : (reason.length > 0 ? reason : ([status isEqualToString:@"PASS"] ? @"任务已完成" : @"执行结束"));
            [self pushHudPayloadToOverlays:@{
                @"active": @NO,
                @"goal": input ?: @"OmniPilot",
                @"thought": finalThought,
                @"step_label": ([status isEqualToString:@"PASS"] ? @"已完成" : status),
                @"mode": req[@"scene_mode"] ?: @"office",
                @"round": resp[@"rounds_executed"] ?: @0,
                @"status": status
            }];
            [self scheduleAutoHideHudAfter:4.5];
        }
    });
}

#pragma mark - Quick Actions & Emergency Stop

- (void)handleQuickAction:(NSDictionary *)req {
    NSString *quick = req[@"quick"] ?: @"";
    NSString *plat = req[@"platform"] ?: @"macos";
    if ([quick isEqualToString:@"remote_doctor"]) {
        [self emitToJS:@"setRunning" payload:@{@"running": @YES, @"label": @"远程连通与会话体检中..."}];
        NSMutableArray *args = [@[@"--platform", plat] mutableCopy];
        NSString *sshT = req[@"ssh_target"] ?: @"";
        if (sshT.length > 0) {
            [args addObjectsFromArray:@[@"--ssh-target", sshT, @"--ssh-port", [NSString stringWithFormat:@"%@", req[@"ssh_port"] ?: @22]]];
            NSString *credId = req[@"ssh_cred_id"] ?: req[@"active_remote_id"] ?: @"";
            NSString *authMode = req[@"ssh_auth_mode"] ?: @"";
            NSString *keyPath = req[@"ssh_key_path"] ?: @"";
            if (credId.length > 0) [args addObjectsFromArray:@[@"--ssh-cred-id", credId]];
            if (authMode.length > 0) [args addObjectsFromArray:@[@"--ssh-auth-mode", authMode]];
            if (keyPath.length > 0) [args addObjectsFromArray:@[@"--ssh-key-path", keyPath]];
        }
        NSString *hSer = req[@"harmony_serial"] ?: @"";
        if (hSer.length > 0) [args addObjectsFromArray:@[@"--harmony-serial", hSer]];
        [args addObject:@"doctor"];
        [self runQuickCLISplit:args completion:^(NSString *out, NSString *err, int code) {
            NSDictionary *parsed = [self parseJSONObjectFromOutput:out];
            BOOL ready = parsed ? [parsed[@"ready"] boolValue] : (code == 0);
            NSString *reason = parsed ? (parsed[@"reason"] ?: @"ok") : (err.length > 0 ? [err stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]] : (code == 0 ? @"ok" : @"远程连通失败，请检查 SSH 免密或 hdc 设备"));
            NSString *warn = parsed ? (parsed[@"warning"] ?: @"") : @"";
            NSString *remed = parsed ? (parsed[@"remediation"] ?: @"") : @"";
            NSString *statusStr = ready ? (warn.length > 0 ? @"REVIEW" : @"PASS") : @"FAIL";
            NSMutableString *sum = [NSMutableString stringWithFormat:@"远程体检 [%@] · %@ (%@)", plat, (ready ? @"就绪" : @"异常"), reason];
            if (warn.length > 0 && ![reason containsString:warn]) [sum appendFormat:@" · %@", warn];
            if (!ready && remed.length > 0) [sum appendFormat:@" · 建议：%@", remed];
            [self emitToJS:@"onRunResult" payload:@{
                @"status": statusStr,
                @"summary": sum,
                @"remote_doctor": (parsed ?: @{})
            }];
        }];
        return;
    }
    if ([quick isEqualToString:@"inspect"]) {
        NSString *app = [(req[@"app"] ?: @"") stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        NSString *outDir = [NSString stringWithFormat:@"/tmp/omni_bar_inspect_%ld", (long)[[NSDate date] timeIntervalSince1970]];
        [self emitToJS:@"setRunning" payload:@{@"running": @YES, @"label": @"后台探测目标窗口..."}];
        if (![plat isEqualToString:@"macos"]) {
            NSMutableArray *args = [@[@"--platform", plat] mutableCopy];
            NSString *sshT = req[@"ssh_target"] ?: @"";
            if (sshT.length > 0) [args addObjectsFromArray:@[@"--ssh-target", sshT, @"--ssh-port", [NSString stringWithFormat:@"%@", req[@"ssh_port"] ?: @22]]];
            NSString *hSer = req[@"harmony_serial"] ?: @"";
            if (hSer.length > 0) [args addObjectsFromArray:@[@"--harmony-serial", hSer]];
            [args addObjectsFromArray:@[@"inspect", @"--out-dir", outDir, @"--no-privacy-guard"]];
            if (app.length > 0) [args addObjectsFromArray:@[@"--app", app]];
            [self runQuickCLISplit:args completion:^(NSString *out, NSString *err, int code) {
                NSDictionary *parsed = [self parseJSONObjectFromOutput:out];
                BOOL ok = (code == 0 && (parsed == nil || [parsed[@"ok"] boolValue]));
                if (ok && parsed) {
                    NSString *sum = [NSString stringWithFormat:@"远程 Inspect PASS [%@] · %@ · 抓帧 %.0fms · %@ 个控件 · %@",
                                     plat, parsed[@"frame_size"] ?: @"", [parsed[@"capture_latency_ms"] doubleValue], parsed[@"ui_node_count"] ?: @0, outDir];
                    [self emitToJS:@"onRunResult" payload:@{
                        @"status": @"PASS",
                        @"summary": sum,
                        @"duration_ms": parsed[@"capture_latency_ms"] ?: @0
                    }];
                } else {
                    NSString *errMsg = parsed[@"reason"] ?: parsed[@"error"] ?: [err stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
                    if (errMsg.length == 0) errMsg = @"远程探测失败，请检查目标会话/连通性";
                    [self emitToJS:@"onRunResult" payload:@{
                        @"status": @"ERROR",
                        @"summary": [NSString stringWithFormat:@"远程 Inspect 失败 [%@] · %@", plat, errMsg]
                    }];
                }
            }];
            return;
        }
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
            NSMutableDictionary *rpc = [@{
                @"op": @"inspect",
                @"platform": plat,
                @"background_mode": @([req[@"background_mode"] boolValue]),
                @"out_dir": outDir,
                @"no_privacy_guard": @YES
            } mutableCopy];
            if (app.length > 0) rpc[@"app"] = app;
            NSDictionary *res = [self sendWarmDaemonRPC:rpc timeoutSec:15];
            if (res && [res[@"ok"] boolValue]) {
                NSString *resolved = res[@"resolved_app"] ?: app ?: @"当前窗";
                NSString *sum = [NSString stringWithFormat:@"Inspect PASS [%@] · 抓帧 %.0fms · %@ 个控件 · %@",
                                 resolved, [res[@"capture_latency_ms"] doubleValue], res[@"ui_node_count"] ?: @0, res[@"frame_size"] ?: @""];
                [self emitToJS:@"onRunResult" payload:@{
                    @"status": @"PASS",
                    @"summary": sum,
                    @"resolved_app": resolved,
                    @"duration_ms": res[@"daemon_dispatch_ms"] ?: @0
                }];
            } else {
                [self emitToJS:@"onRunResult" payload:@{@"status": @"ERROR", @"summary": res[@"error"] ?: @"未找到可探测窗口，请先打开目标应用"}];
            }
        });
        return;
    }
    if ([quick isEqualToString:@"learn_lexicon"]) {
        NSString *outLex = [NSString stringWithFormat:@"/tmp/omni_lexicon_%ld.json", (long)[[NSDate date] timeIntervalSince1970]];
        NSString *app = [(req[@"app"] ?: @"") stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        BOOL bg = (req[@"background_mode"] != nil) ? [req[@"background_mode"] boolValue] : YES;
        [self emitToJS:@"setRunning" payload:@{@"running": @YES, @"label": (bg ? @"后台无感提取控件词典 (0抢鼠)..." : @"前台悬停采词中...")}];
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
            NSMutableDictionary *rpc = [@{
                @"op": @"learn-lexicon",
                @"platform": plat,
                @"background_mode": @(bg),
                @"output": outLex,
                @"roi": @"0.0,0.0,1.0,0.18",
                @"no_privacy_guard": @YES
            } mutableCopy];
            if (app.length > 0) rpc[@"app"] = app;
            NSDictionary *res = [self sendWarmDaemonRPC:rpc timeoutSec:45];
            if (res && [res[@"ok"] boolValue]) {
                NSString *resolved = res[@"resolved_app"] ?: app ?: @"当前窗";
                NSNumber *cnt = res[@"learned_count"] ?: res[@"entry_count"] ?: @0;
                [self emitToJS:@"onRunResult" payload:@{
                    @"status": @"PASS",
                    @"resolved_app": resolved,
                    @"duration_ms": res[@"daemon_dispatch_ms"] ?: @0,
                    @"summary": [NSString stringWithFormat:@"词典提取 PASS [%@] · %@ 项 (%@) · %@", resolved, cnt, (bg ? @"0抢鼠后台" : @"前台悬停"), outLex]
                }];
            } else {
                NSString *err = res[@"reason"] ?: res[@"error"] ?: @"词典提取失败：未识别到有效控件或文本词条";
                [self emitToJS:@"onRunResult" payload:@{
                    @"status": @"FAIL",
                    @"resolved_app": res[@"resolved_app"] ?: app ?: @"",
                    @"summary": err
                }];
            }
        });
    }
}

- (void)performEmergencyStop {
    NSString *line = [NSString stringWithFormat:@"{\"command\":\"abort\",\"raw_text\":\"glass_panel_estop\",\"ts\":%.3f}\n",
                      [[NSDate date] timeIntervalSince1970]];
    [line writeToFile:[self steerPath] atomically:YES encoding:NSUTF8StringEncoding error:nil];
    if (self.activeTask && self.activeTask.isRunning) [self.activeTask terminate];
    self.activeTask = nil;
    self.isRunActive = NO;
    [self setHudPollingEnabled:NO];
    [[NSFileManager defaultManager] removeItemAtPath:[self activeLockPath] error:nil];
    if (self.orbPanel.isVisible || self.subtitlePanel.isVisible) {
        [self pushHudPayloadToOverlays:@{
            @"active": @NO,
            @"goal": @"已急停",
            @"thought": @"已触发急停 (ABORT)，动作队列已清空",
            @"step_label": @"已急停",
            @"mode": @"office",
            @"round": @0,
            @"status": @"REVIEW"
        }];
        [self scheduleAutoHideHudAfter:1.6];
    }
    [self emitToJS:@"onRunResult" payload:@{@"status": @"ERROR", @"summary": @"已触发急停 (ABORT)，动作队列已清空"}];
}

#pragma mark - Voice Wake Queue & Live Transcript Consumer (0% CPU when Voice is OFF)

- (unsigned long long)fileSizeAtPath:(NSString *)path {
    NSDictionary *attrs = [[NSFileManager defaultManager] attributesOfItemAtPath:path error:nil];
    return attrs ? [attrs fileSize] : 0ULL;
}

- (void)setVoicePollingEnabled:(BOOL)enabled {
    dispatch_async(dispatch_get_main_queue(), ^{
        if (enabled) {
            if (!self.voicePollTimer) {
                self.lastWakeOffset = [self fileSizeAtPath:[self wakeQueuePath]];
                self.lastSteerOffset = [self fileSizeAtPath:[self steerPath]];
                self.voicePollTimer = [NSTimer scheduledTimerWithTimeInterval:0.25
                                                                       target:self
                                                                     selector:@selector(pollVoiceChannels)
                                                                     userInfo:nil
                                                                      repeats:YES];
            }
        } else {
            if (self.voicePollTimer) {
                [self.voicePollTimer invalidate];
                self.voicePollTimer = nil;
            }
        }
    });
}

- (BOOL)isJarvisHudProcessAlive {
    NSString *pidPath = [[self voiceCacheDir] stringByAppendingPathComponent:@"jarvis_hud.pid"];
    NSString *raw = [NSString stringWithContentsOfFile:pidPath encoding:NSUTF8StringEncoding error:nil];
    pid_t pid = (pid_t)[(raw ?: @"") intValue];
    return (pid > 1 && kill(pid, 0) == 0);
}

- (void)pollVoiceChannels {
    // 1) Read latest live caption / status JSON
    NSData *liveData = [NSData dataWithContentsOfFile:[self voiceLivePath]];
    if (liveData.length > 0) {
        id obj = [NSJSONSerialization JSONObjectWithData:liveData options:0 error:nil];
        if ([obj isKindOfClass:[NSDictionary class]]) {
            NSDictionary *d = (NSDictionary *)obj;
            long long seq = [d[@"seq"] longLongValue];
            if (seq > self.lastVoiceSeq) {
                self.lastVoiceSeq = seq;
                NSString *st = d[@"state"] ?: @"";
                if ([st isEqualToString:@"listening"]) {
                    [self emitToJS:@"onVoiceStatus" payload:@YES];
                } else if ([st isEqualToString:@"permission_denied"]) {
                    [self emitToJS:@"onVoiceStatus" payload:@NO];
                    [self setVoicePollingEnabled:NO];
                }
                [self emitToJS:@"onVoiceLive" payload:d];
            }
        }
    }

    // 2) Tail wake_queue.jsonl for hands-free wake commands ("Omni / 领航员 + 指令")
    NSString *wakePath = [self wakeQueuePath];
    unsigned long long curSize = [self fileSizeAtPath:wakePath];
    if (curSize < self.lastWakeOffset) {
        self.lastWakeOffset = 0;
    }
    if (curSize > self.lastWakeOffset) {
        NSFileHandle *fh = [NSFileHandle fileHandleForReadingAtPath:wakePath];
        if (fh) {
            [fh seekToFileOffset:self.lastWakeOffset];
            NSData *delta = [fh readDataToEndOfFile];
            self.lastWakeOffset = [fh offsetInFile];
            [fh closeFile];
            NSString *chunk = [[NSString alloc] initWithData:delta encoding:NSUTF8StringEncoding] ?: @"";
            for (NSString *rawLine in [chunk componentsSeparatedByCharactersInSet:[NSCharacterSet newlineCharacterSet]]) {
                NSString *line = [rawLine stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
                if (line.length == 0) continue;
                id parsed = [NSJSONSerialization JSONObjectWithData:[line dataUsingEncoding:NSUTF8StringEncoding] options:0 error:nil];
                if (![parsed isKindOfClass:[NSDictionary class]]) continue;
                NSDictionary *ev = (NSDictionary *)parsed;
                NSString *goal = [(ev[@"goal"] ?: @"") stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
                if (goal.length == 0) continue;
                NSString *wwLow = [(ev[@"wake_word"] ?: @"") lowercaseString];
                BOOL isJarvisWake = ([wwLow containsString:@"天枢"] || [wwLow containsString:@"天数"] || [wwLow containsString:@"天书"] || [wwLow containsString:@"天舒"] || [wwLow containsString:@"tianshu"] || [wwLow containsString:@"贾维斯"] || [wwLow containsString:@"jarvis"] || [wwLow containsString:@"小贾"] || [wwLow containsString:@"维斯"]);
                // Let OmniJarvisHUD own J.A.R.V.I.S. wake commands when HUD is active (avoids dual execution & respects HUD voiceprint gate)
                if (isJarvisWake && [self isJarvisHudProcessAlive]) continue;
                [self emitToJS:@"onVoiceWake" payload:ev];
                if (!self.isRunActive) {
                    NSMutableDictionary *voiceReq = [@{
                        @"input": goal,
                        @"platform": self.settings[@"platform"] ?: @"macos",
                        @"app": @"",
                        @"background_mode": @([self.settings[@"background_mode"] boolValue]),
                        @"atomic_restore": @([self.settings[@"atomic_restore"] boolValue]),
                        @"teach_mode": @([self.settings[@"teach_mode"] boolValue]),
                        @"scene_mode": self.settings[@"scene_mode"] ?: @"office",
                        @"hud_orb": (self.settings[@"hud_orb"] != nil ? self.settings[@"hud_orb"] : @YES),
                        @"running_label": [NSString stringWithFormat:@"🎙 语音执行「%@」...", goal]
                    } mutableCopy];
                    [self executeRunRequest:voiceReq];
                }
            }
        }
    }

    // 3) During active run, watch steer.jsonl for instant voice abort/pause
    if (self.isRunActive) {
        NSString *sPath = [self steerPath];
        unsigned long long sSize = [self fileSizeAtPath:sPath];
        if (sSize < self.lastSteerOffset) self.lastSteerOffset = 0;
        if (sSize > self.lastSteerOffset) {
            NSFileHandle *sfh = [NSFileHandle fileHandleForReadingAtPath:sPath];
            if (sfh) {
                [sfh seekToFileOffset:self.lastSteerOffset];
                NSData *sDelta = [sfh readDataToEndOfFile];
                self.lastSteerOffset = [sfh offsetInFile];
                [sfh closeFile];
                NSString *sTxt = [[NSString alloc] initWithData:sDelta encoding:NSUTF8StringEncoding] ?: @"";
                if ([sTxt containsString:@"\"command\":\"abort\""] || [sTxt containsString:@"\"command\":\"pause\""]) {
                    [self performEmergencyStop];
                }
            }
        }
    }
}

#pragma mark - WKScriptMessageHandler Bridge

- (void)userContentController:(WKUserContentController *)userContentController didReceiveScriptMessage:(WKScriptMessage *)message {
    if (![message.body isKindOfClass:[NSDictionary class]]) return;
    NSDictionary *msg = (NSDictionary *)message.body;
    NSString *act = msg[@"action"] ?: @"";

    if ([act isEqualToString:@"ready"]) {
        NSMutableDictionary *initPayload = [self.settings mutableCopy];
        NSString *masked = [self maskedApiKeyPreview];
        initPayload[@"has_api_key"] = @(masked.length > 0);
        initPayload[@"api_key_masked"] = masked ?: @"";
        initPayload[@"last_report_path"] = self.lastReportPath ?: @"";
        initPayload[@"history"] = self.history ?: @[];
        [self emitToJS:@"hydrate" payload:initPayload];
        [self warmDaemonAndDoctor];
    } else if ([act isEqualToString:@"startDrag"]) {
        NSEvent *ev = [NSApp currentEvent];
        if (ev) [self.panel performWindowDragWithEvent:ev];
    } else if ([act isEqualToString:@"startOrbDrag"]) {
        NSEvent *ev = [NSApp currentEvent];
        if (ev) [self.orbPanel performWindowDragWithEvent:ev];
    } else if ([act isEqualToString:@"hudExpand"]) {
        [self.orbPanel orderOut:nil];
        [self.panel orderFrontRegardless];
        [NSApp activateIgnoringOtherApps:YES];
    } else if ([act isEqualToString:@"hudStop"]) {
        [self performEmergencyStop];
        [self.orbPanel orderOut:nil];
        [self.panel orderFrontRegardless];
    } else if ([act isEqualToString:@"previewHud"]) {
        BOOL on = [msg[@"enabled"] boolValue];
        if (on) {
            NSString *goal = [(msg[@"goal"] ?: @"") stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
            if (goal.length == 0) goal = @"打一局金铲铲之战";
            NSString *mode = msg[@"scene_mode"] ?: @"game";
            NSString *sampleThought = [mode isEqualToString:@"game"]
                ? @"留一组心之钢对子，为后续升星和凑羁绊做准备（底部字幕完全鼠标穿透）"
                : @"实时思维解说字幕已就绪：执行任务时自动浮现，鼠标穿透零遮挡";
            // Hide main panel briefly only if previewing top orb, or show bottom subtitle cleanly without overlapping panel!
            [self showFloatingHudWithGoal:goal mode:mode thought:sampleThought collapseMain:NO];
            [self scheduleAutoHideHudAfter:4.5];
        } else if (!self.isRunActive) {
            [self hideFloatingHud];
        }
    } else if ([act isEqualToString:@"resize"]) {
        CGFloat nw = [msg[@"width"] doubleValue];
        CGFloat nh = [msg[@"height"] doubleValue];
        if (nw >= 300 && nh >= 44) {
            NSRect cur = self.panel.frame;
            CGFloat topY = NSMaxY(cur);
            CGFloat midX = NSMidX(cur);
            NSRect next = NSMakeRect(round(midX - nw / 2.0), round(topY - nh), nw, nh);
            [self.panel setFrame:next display:YES animate:YES];
        }
    } else if ([act isEqualToString:@"openPrivacy"]) {
        NSString *pane = msg[@"pane"] ?: @"screen";
        if ([pane isEqualToString:@"screen"]) {
            if (@available(macOS 10.15, *)) {
                if (!CGPreflightScreenCaptureAccess()) {
                    CGRequestScreenCaptureAccess();
                }
            }
            [[NSWorkspace sharedWorkspace] openURL:[NSURL URLWithString:@"x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"]];
        } else if ([pane isEqualToString:@"speech"]) {
            [[NSWorkspace sharedWorkspace] openURL:[NSURL URLWithString:@"x-apple.systempreferences:com.apple.preference.security?Privacy_SpeechRecognition"]];
        } else if ([pane isEqualToString:@"mic"]) {
            [[NSWorkspace sharedWorkspace] openURL:[NSURL URLWithString:@"x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"]];
        } else {
            if (!AXIsProcessTrusted()) {
                NSDictionary *opts = @{(__bridge NSString *)kAXTrustedCheckOptionPrompt: @YES};
                AXIsProcessTrustedWithOptions((__bridge CFDictionaryRef)opts);
            }
            [[NSWorkspace sharedWorkspace] openURL:[NSURL URLWithString:@"x-apple.systempreferences:com.apple.preference.security?Privacy_Accessibility"]];
        }
    } else if ([act isEqualToString:@"togglePin"]) {
        BOOL pinned = [msg[@"pinned"] boolValue];
        self.panel.floatingPanel = pinned;
        self.panel.level = pinned ? NSFloatingWindowLevel : NSNormalWindowLevel;
    } else if ([act isEqualToString:@"listWindows"]) {
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
            NSDictionary *wl = [self sendWarmDaemonRPC:@{@"op": @"list-windows", @"platform": @"macos"} timeoutSec:4];
            if (wl && [wl[@"windows"] isKindOfClass:[NSArray class]]) {
                [self emitToJS:@"onWindowList" payload:wl[@"windows"]];
            }
        });
    } else if ([act isEqualToString:@"hide"]) {
        [self.panel orderOut:nil];
    } else if ([act isEqualToString:@"pickRecipe"]) {
        NSOpenPanel *op = [NSOpenPanel openPanel];
        op.title = @"选择 Omni-UI-Pilot 测试剧本 (.json)";
        op.canChooseFiles = YES;
        op.canChooseDirectories = NO;
        if ([op runModal] == NSModalResponseOK && op.URL) {
            NSString *js = [NSString stringWithFormat:@"window.__omniBridge.setRecipePath(%@);",
                            [[NSString alloc] initWithData:[NSJSONSerialization dataWithJSONObject:op.URL.path options:NSJSONWritingFragmentsAllowed error:nil] encoding:NSUTF8StringEncoding]];
            [self.webView evaluateJavaScript:js completionHandler:nil];
        }
    } else if ([act isEqualToString:@"run"]) {
        [self executeRunRequest:msg];
    } else if ([act isEqualToString:@"quickAction"]) {
        [self handleQuickAction:msg];
    } else if ([act isEqualToString:@"emergencyStop"]) {
        [self performEmergencyStop];
    } else if ([act isEqualToString:@"toggleVoice"]) {
        [self emitToJS:@"setRunning" payload:@{@"running": @YES, @"label": @"正在切换端侧语音..."}];
        [self runQuickCLI:@[@"voice-daemon", @"status"] completion:^(NSString *out, int code) {
            BOOL running = [out containsString:@"\"running\": true"];
            NSArray *cmd = running ? @[@"voice-daemon", @"stop"] : @[@"voice-daemon", @"start", @"--idle-timeout-sec", @"86400"];
            [self runQuickCLI:cmd completion:^(NSString *o2, int c2) {
                NSData *d = [o2 dataUsingEncoding:NSUTF8StringEncoding];
                id parsed = d ? [NSJSONSerialization JSONObjectWithData:d options:0 error:nil] : nil;
                NSDictionary *dict = [parsed isKindOfClass:[NSDictionary class]] ? (NSDictionary *)parsed : @{};
                if (running) {
                    [self setVoicePollingEnabled:NO];
                    [self emitToJS:@"onRunResult" payload:@{@"status": @"PASS", @"summary": @"端侧语音已关闭 (0% CPU)"}];
                } else if ([dict[@"running"] boolValue]) {
                    [self setVoicePollingEnabled:YES];
                    [self emitToJS:@"onRunResult" payload:@{@"status": @"PASS", @"summary": [NSString stringWithFormat:@"🎙 语音已开启 (PID %@) · 喊「天枢 + 指令」自动执行（兼容旧唤醒词），直接说话则实时听写进输入框", dict[@"pid"] ?: @""]}];
                } else if ([dict[@"awaiting_permission"] boolValue]) {
                    [self setVoicePollingEnabled:YES];
                    [self emitToJS:@"onRunResult" payload:@{@"status": @"REVIEW", @"summary": dict[@"startup_error"] ?: @"请在弹出的系统对话框中点「允许」语音识别与麦克风权限"}];
                } else {
                    [self setVoicePollingEnabled:NO];
                    [self emitToJS:@"onRunResult" payload:@{@"status": @"ERROR", @"summary": dict[@"startup_error"] ?: @"端侧语音启动失败，请到环境体检授权语音识别与麦克风"}];
                }
                [self runDoctorProbe];
            }];
        }];
    } else if ([act isEqualToString:@"revealApiKey"]) {
        NSString *s = [self loadApiKeyFromKeychain];
        if (s.length == 0) {
            NSString *raw = [NSString stringWithContentsOfFile:[self apiKeyVaultPath] encoding:NSUTF8StringEncoding error:nil];
            s = [(raw ?: @"") stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        }
        [self emitToJS:@"onApiKeyRevealed" payload:@{@"ok": @(s.length > 0), @"api_key": s ?: @""}];
    } else if ([act isEqualToString:@"fetchModels"]) {
        NSMutableDictionary *rpc = [@{
            @"op": @"list-models",
            @"interactive_keychain": @YES,
            @"endpoint": msg[@"endpoint"] ?: (self.settings[@"endpoint"] ?: @""),
            @"api_key_env": msg[@"api_key_env"] ?: (self.settings[@"api_key_env"] ?: @"OPENAI_API_KEY")
        } mutableCopy];
        NSString *unsavedKey = [(msg[@"api_key"] ?: @"") stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        if (unsavedKey.length > 0) rpc[@"api_key"] = unsavedKey;
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
            NSDictionary *res = [self sendWarmDaemonRPC:rpc timeoutSec:115];
            BOOL ok = [res[@"ok"] boolValue];
            [self emitToJS:@"onModelsFetched" payload:@{
                @"ok": @(ok),
                @"models": ([res[@"models"] isKindOfClass:[NSArray class]] ? res[@"models"] : @[]),
                @"count": res[@"count"] ?: @0,
                @"message": res[@"message"] ?: (ok ? @"模型列表已更新" : @"获取模型失败，请检查 Endpoint 与 API 密钥")
            }];
        });
    } else if ([act isEqualToString:@"testModel"]) {
        NSMutableDictionary *rpc = [@{
            @"op": @"test-model",
            @"interactive_keychain": @YES,
            @"skip_catalog_probe": @YES,
            @"endpoint": msg[@"endpoint"] ?: (self.settings[@"endpoint"] ?: @""),
            @"model": msg[@"model"] ?: (self.settings[@"model"] ?: @""),
            @"api_key_env": msg[@"api_key_env"] ?: (self.settings[@"api_key_env"] ?: @"OPENAI_API_KEY")
        } mutableCopy];
        NSString *unsavedKey = [(msg[@"api_key"] ?: @"") stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        if (unsavedKey.length > 0) rpc[@"api_key"] = unsavedKey;
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
            NSDictionary *res = [self sendWarmDaemonRPC:rpc timeoutSec:115];
            BOOL ok = [res[@"ok"] boolValue];
            [self emitToJS:@"onModelTestResult" payload:@{
                @"ok": @(ok),
                @"message": res[@"message"] ?: (ok ? @"模型连通 PASS" : @"模型测试失败")
            }];
        });
    } else if ([act isEqualToString:@"probeRemote"]) {
        NSArray *nodes = [msg[@"nodes"] isKindOfClass:[NSArray class]] ? msg[@"nodes"] : @[];
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
            NSDictionary *pr = [self sendWarmDaemonRPC:@{@"op": @"probe-remote", @"nodes": nodes} timeoutSec:8];
            NSDictionary *hi = [self sendWarmDaemonRPC:@{@"op": @"host-info"} timeoutSec:4];
            if (pr && [pr[@"probes"] isKindOfClass:[NSArray class]]) {
                [self emitToJS:@"onRemoteProbes" payload:@{
                    @"probes": pr[@"probes"],
                    @"hdc_devices": ([hi[@"hdc_devices"] isKindOfClass:[NSArray class]] ? hi[@"hdc_devices"] : @[])
                }];
            }
        });
    } else if ([act isEqualToString:@"openReport"]) {
        [self refreshLastReportPath];
        NSString *p = ([msg[@"path"] isKindOfClass:[NSString class]] && [msg[@"path"] length] > 0) ? msg[@"path"] : self.lastReportPath;
        if (p.length > 0 && [[NSFileManager defaultManager] fileExistsAtPath:p]) {
            [[NSWorkspace sharedWorkspace] openURL:[NSURL fileURLWithPath:p]];
        } else {
            [self emitToJS:@"onRunResult" payload:@{@"status": @"REVIEW", @"summary": @"尚未找到战报 HTML，请先执行一次测试剧本或任务"}];
        }
    } else if ([act isEqualToString:@"doctor"]) {
        [self runDoctorProbe];
    } else if ([act isEqualToString:@"restartDaemon"]) {
        dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
            [self stopManagedDaemon];
            [NSThread sleepForTimeInterval:0.25];
            [self warmDaemonAndDoctor];
        });
    } else if ([act isEqualToString:@"saveSettings"]) {
        for (NSString *k in @[@"platform", @"active_scope", @"active_remote_id", @"browser_engine", @"kb_dir", @"remote_nodes", @"background_mode", @"atomic_restore", @"teach_mode", @"permission_mode", @"scene_mode", @"hud_orb", @"text_only_ocr", @"target_app", @"ssh_target", @"ssh_port", @"backend", @"endpoint", @"model", @"api_key_env", @"python_bin", @"workbench_script"]) {
            if (msg[k] != nil) {
                if ([k isEqualToString:@"remote_nodes"] && [msg[k] isKindOfClass:[NSArray class]]) {
                    NSMutableArray *cleanNodes = [NSMutableArray array];
                    for (id item in (NSArray *)msg[k]) {
                        if ([item isKindOfClass:[NSDictionary class]]) {
                            NSMutableDictionary *copy = [(NSDictionary *)item mutableCopy];
                            [copy removeObjectForKey:@"password"];
                            [copy removeObjectForKey:@"ssh_password"];
                            [cleanNodes addObject:copy];
                        }
                    }
                    self.settings[k] = cleanNodes;
                } else {
                    self.settings[k] = msg[k];
                }
            }
        }
        BOOL keyTouched = NO;
        if ([msg[@"clear_api_key"] boolValue]) {
            [self clearApiKeyVault];
            keyTouched = YES;
        } else if ([msg[@"api_key"] isKindOfClass:[NSString class]]) {
            NSString *rawKey = [(NSString *)msg[@"api_key"] stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
            if (rawKey.length > 0) {
                if ([self looksLikeEnvVarName:rawKey]) {
                    NSString *envName = [rawKey hasPrefix:@"$"] ? [rawKey substringFromIndex:1] : rawKey;
                    self.settings[@"api_key_env"] = envName;
                    [self clearApiKeyVault];
                } else {
                    [self saveApiKeyToVault:rawKey];
                }
                keyTouched = YES;
            }
        }
        [self saveSettings];
        if (keyTouched) {
            NSString *masked = [self maskedApiKeyPreview];
            [self emitToJS:@"onApiKeyStatus" payload:@{
                @"has_api_key": @(masked.length > 0),
                @"api_key_masked": masked ?: @"",
                @"api_key_env": self.settings[@"api_key_env"] ?: @"OPENAI_API_KEY"
            }];
        }
    }
}

#pragma mark - Menu Actions

- (void)togglePanel:(id)sender {
    if (self.panel.isVisible) [self.panel orderOut:nil];
    else [self.panel orderFrontRegardless];
}
- (void)menuOpenReport:(id)sender {
    [self refreshLastReportPath];
    if (self.lastReportPath.length > 0) [[NSWorkspace sharedWorkspace] openURL:[NSURL fileURLWithPath:self.lastReportPath]];
}
- (void)menuStop:(id)sender { [self performEmergencyStop]; }
- (void)menuQuit:(id)sender { [self performEmergencyStop]; [NSApp terminate:nil]; }

@end

int main(int argc, const char *argv[]) {
    @autoreleasepool {
        NSApplication *app = [NSApplication sharedApplication];
        OmniPilotAppDelegate *del = [[OmniPilotAppDelegate alloc] init];
        app.delegate = del;
        [app run];
    }
    return 0;
}
