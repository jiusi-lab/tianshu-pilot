// OmniJarvisHUD.m — J.A.R.V.I.S. Mark-III Sculptural 3D Holographic Companion for macOS
// Zero Dock icon, zero TCC permissions required, Carbon global hotkeys (Option+Space & Cmd+Shift+J),
// permanent macOS menu bar icon, auto light/dark VisionOS surface adaptation, self-healing warm daemon RPC,
// and bulletproof 50ms two-step voice wake-latch ("贾维斯" -> 22s follow-up -> command).

#import <Carbon/Carbon.h>
#import <Cocoa/Cocoa.h>
#import <QuartzCore/QuartzCore.h>
#import <WebKit/WebKit.h>
#include <fcntl.h>
#include <math.h>
#include <sys/file.h>
#include <signal.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <unistd.h>

static const CGFloat kCoreBoxSize = 240.0;
static const CGFloat kExpandedWidth = 674.0;
static const CGFloat kCoreHitRadius = 26.0;
static const CGFloat kCoreInteractiveRadius = 34.0; // Tight glowing sphere radius (~6.3% of 240x240; outer rings & corners stay 100% click-through)
static const CGFloat kCoreHoverGraceRadius = 40.0;  // Smooth hysteresis exit radius to eliminate edge flicker

@interface JarvisPanel : NSPanel
@property (nonatomic, assign) BOOL allowKeyFocus;
@end

@implementation JarvisPanel
- (BOOL)canBecomeKeyWindow { return self.allowKeyFocus; }
- (BOOL)canBecomeMainWindow { return NO; }
@end

@interface JarvisHUDApp : NSObject <NSApplicationDelegate, WKScriptMessageHandler, WKNavigationDelegate>
@property (nonatomic, strong) JarvisPanel *panel;
@property (nonatomic, strong) WKWebView *webView;
@property (nonatomic, strong) NSStatusItem *statusItem;
@property (nonatomic, strong) NSTimer *pollTimer;
@property (nonatomic, strong) NSTimer *collapseTimer;
@property (nonatomic, assign) EventHotKeyRef hotKeyOptSpace;
@property (nonatomic, assign) EventHotKeyRef hotKeyCmdShiftJ;
@property (nonatomic, assign) BOOL isExpanded;
@property (nonatomic, assign) BOOL sideIsLeft;
@property (nonatomic, assign) BOOL ttsEnabled;
@property (nonatomic, assign) BOOL voiceDesired;
@property (nonatomic, assign) BOOL isBusy;
@property (nonatomic, assign) NSUInteger turnGeneration;
@property (nonatomic, strong) dispatch_queue_t positionQueue;
@property (nonatomic, assign) NSTimeInterval lastRendererExit;
@property (nonatomic, assign) NSUInteger rendererExits;
@property (nonatomic, copy) NSString *themeName;
@property (nonatomic, copy) NSString *surfaceMode; // "auto" | "dark" | "light"
@property (nonatomic, assign) NSPoint coreCenter;
@property (nonatomic, assign) long long lastStateSeq;
@property (nonatomic, assign) long long lastVoiceSeq;
@property (nonatomic, assign) long long lastHandledFinalSeq;
@property (nonatomic, assign) BOOL wakeLatched;
@property (nonatomic, assign) BOOL bareWakeAcked;
@property (nonatomic, assign) NSTimeInterval followUpUntil;
@property (nonatomic, assign) NSTimeInterval lastWakePartialChangeTs;
@property (nonatomic, copy) NSString *lastWakePartialText;
@property (nonatomic, copy) NSString *pendingCmdText;
@property (nonatomic, assign) NSTimeInterval pendingCmdChangeTs;
@property (nonatomic, assign) BOOL pendingCmdDispatched;
@property (nonatomic, copy) NSString *lastDispatchedCmd;
@property (nonatomic, assign) NSTimeInterval lastDispatchedTs;
@property (nonatomic, assign) NSTimeInterval lastVoiceStatusCheck;
@property (nonatomic, assign) BOOL voiceRunningCached;
@property (nonatomic, copy) NSString *statePath;
@property (nonatomic, copy) NSString *cmdFilePath;
@property (nonatomic, copy) NSString *voiceLivePath;
@property (nonatomic, copy) NSString *speakingLockPath;
@property (nonatomic, copy) NSString *pttLockPath;
@property (nonatomic, copy) NSString *defaultClipPath;
@property (nonatomic, copy) NSString *latestClipPath;
@property (nonatomic, copy) NSString *posConfigPath;
@property (nonatomic, copy) NSString *pidFilePath;
@property (nonatomic, copy) NSString *sockPath;
@property (nonatomic, assign) NSTimeInterval pttDownSince;
@property (nonatomic, assign) BOOL pttActive;
@property (nonatomic, assign) BOOL pttReleasePending;
@property (nonatomic, assign) NSTimeInterval pttReleaseDeadline;
@property (nonatomic, assign) NSTimeInterval pttLastReleaseTs;
@property (nonatomic, assign) BOOL enrolling;
@property (nonatomic, assign) NSInteger enrollStep;
@property (nonatomic, strong) NSArray<NSString *> *enrollPrompts;
@property (nonatomic, strong) NSMutableArray<NSString *> *enrollWavs;
@property (nonatomic, copy) NSString *enrollLastText;
@property (nonatomic, copy) NSString *enrollLastCommittedText;
@property (nonatomic, assign) NSTimeInterval enrollTextChangeTs;
@property (nonatomic, assign) NSTimeInterval enrollLastStepTs;
@property (nonatomic, assign) NSTimeInterval enrollClipMtime;
@property (nonatomic, assign) BOOL vpEnrolled;
@property (nonatomic, assign) BOOL vpEnabled;
@property (nonatomic, copy) NSString *vpMode;
@property (nonatomic, copy) NSString *activeExternalApp;
@property (nonatomic, assign) NSTimeInterval lastPrewarmTs;
@property (nonatomic, assign) NSTimeInterval lastVoiceAutoReviveTs;
@property (nonatomic, assign) NSRect lensViewportRect;
@property (nonatomic, strong) id globalMouseMonitor;
@property (nonatomic, strong) id localMouseMonitor;
@property (nonatomic, copy) NSString *activeRunLockPath;
@property (nonatomic, assign) BOOL activeGuiRunCached;
@property (nonatomic, assign) BOOL isCollapsing;
@property (nonatomic, strong) NSTimer *shrinkAfterCollapseTimer;
@property (nonatomic, assign) BOOL hoveringCore;
@property (nonatomic, assign) BOOL coreMouseDown;
@property (nonatomic, assign) BOOL coreDragActive;
@property (nonatomic, assign) BOOL cardDragCandidate;
@property (nonatomic, assign) BOOL cardDragActive;
@property (nonatomic, assign) NSPoint dragStartMouse;
@property (nonatomic, assign) NSPoint dragStartOrigin;
@property (nonatomic, assign) NSPoint dragLastMouse;
@property (nonatomic, assign) NSTimeInterval dragLastVelPushTs;
@property (nonatomic, assign) NSTimeInterval lastCoreClickTs;
@property (nonatomic, assign) NSTimeInterval lastExpandTs;
@property (nonatomic, assign) NSUInteger nativeDragEventsCount;
- (void)handleGlobalHotkey;
- (void)updateMousePassthrough;
@end

static JarvisHUDApp *gHudApp = nil;

static void handleTermSignal(int sig) {
    (void)sig;
    dispatch_async(dispatch_get_main_queue(), ^{
        [NSApp terminate:nil];
    });
}

static OSStatus hotKeyCallback(EventHandlerCallRef nextHandler, EventRef theEvent, void *userData) {
    (void)nextHandler;
    (void)theEvent;
    (void)userData;
    dispatch_async(dispatch_get_main_queue(), ^{
        [gHudApp handleGlobalHotkey];
    });
    return noErr;
}

@implementation JarvisHUDApp

- (NSString *)resolveHtmlPath {
    NSString *home = NSHomeDirectory();
    NSString *exeDir = [[[NSBundle mainBundle] executablePath] stringByDeletingLastPathComponent];
    NSArray<NSString *> *candidates = @[
        [home stringByAppendingPathComponent:@".local/share/omni-ui-pilot/ui/jarvis_orb.html"],
        @"/Applications/OmniPilot.app/Contents/Resources/ui/jarvis_orb.html",
        [[exeDir stringByDeletingLastPathComponent] stringByAppendingPathComponent:@"ui/jarvis_orb.html"]
    ];
    NSFileManager *fm = [NSFileManager defaultManager];
    for (NSString *p in candidates) {
        if ([fm fileExistsAtPath:p]) return p;
    }
    return candidates[0];
}

- (NSString *)resolveWorkbenchScript {
    NSString *home = NSHomeDirectory();
    NSString *settingsPath = [home stringByAppendingPathComponent:@".config/omni-ui-pilot/settings.json"];
    NSData *d = [NSData dataWithContentsOfFile:settingsPath];
    if (d) {
        NSDictionary *cfg = [NSJSONSerialization JSONObjectWithData:d options:0 error:nil];
        if ([cfg isKindOfClass:[NSDictionary class]]) {
            NSString *wb = cfg[@"workbench_script"];
            if ([wb isKindOfClass:[NSString class]] && wb.length > 0 && [[NSFileManager defaultManager] fileExistsAtPath:wb]) {
                return wb;
            }
        }
    }
    NSArray<NSString *> *cands = @[
        [home stringByAppendingPathComponent:@".local/share/omni-ui-pilot/scripts/workbench.py"],
        @"/Applications/OmniPilot.app/Contents/Resources/scripts/workbench.py"
    ];
    for (NSString *p in cands) {
        if ([[NSFileManager defaultManager] fileExistsAtPath:p]) return p;
    }
    return cands[0];
}

- (NSString *)resolvePythonBin {
    NSString *settingsPath = [NSHomeDirectory() stringByAppendingPathComponent:@".config/omni-ui-pilot/settings.json"];
    NSData *d = [NSData dataWithContentsOfFile:settingsPath];
    if (d) {
        NSDictionary *cfg = [NSJSONSerialization JSONObjectWithData:d options:0 error:nil];
        if ([cfg isKindOfClass:[NSDictionary class]]) {
            NSString *py = cfg[@"python_bin"];
            if ([py isKindOfClass:[NSString class]] && py.length > 0 && [[NSFileManager defaultManager] isExecutableFileAtPath:py]) {
                return py;
            }
        }
    }
    NSArray<NSString *> *cands = @[
        [NSHomeDirectory() stringByAppendingPathComponent:@".local/share/omni-ui-pilot/venv/bin/python3"],
        @"/opt/homebrew/bin/python3",
        @"/usr/local/bin/python3",
        @"/usr/bin/python3"
    ];
    for (NSString *p in cands) {
        if ([[NSFileManager defaultManager] isExecutableFileAtPath:p]) return p;
    }
    return @"/usr/bin/python3";
}

- (BOOL)isIgnoredSystemOrSelfApp:(NSString *)name {
    if (!name || name.length == 0) return YES;
    NSString *low = [name lowercaseString];
    return ([low containsString:@"omnijarvis"] ||
            [low containsString:@"omnipilot"] ||
            [low isEqualToString:@"loginwindow"] ||
            [low isEqualToString:@"dock"] ||
            [low isEqualToString:@"window server"] ||
            [low isEqualToString:@"control center"] ||
            [low isEqualToString:@"notification center"]);
}

- (NSString *)frontmostContextAppName {
    NSRunningApplication *front = [[NSWorkspace sharedWorkspace] frontmostApplication];
    NSString *name = front.localizedName ?: @"";
    if (![self isIgnoredSystemOrSelfApp:name]) {
        self.activeExternalApp = name;
        return name;
    }
    return self.activeExternalApp ?: @"";
}

- (void)pushContextAppToJS:(NSString *)appName {
    NSString *val = appName ?: @"";
    NSString *esc = [[val stringByReplacingOccurrencesOfString:@"\\" withString:@"\\\\"]
                     stringByReplacingOccurrencesOfString:@"'" withString:@"\\'"];
    [self evalJS:[NSString stringWithFormat:@"window.__jarvis && window.__jarvis.setContextApp('%@');", esc]];
}

- (void)refreshFrontmostContextAppAndPush {
    NSString *ctx = [self frontmostContextAppName];
    if (ctx.length > 0) {
        [self pushContextAppToJS:ctx];
    }
}

- (void)onWorkspaceAppActivated:(NSNotification *)note {
    NSRunningApplication *app = note.userInfo[NSWorkspaceApplicationKey];
    NSString *name = app.localizedName ?: @"";
    if (![self isIgnoredSystemOrSelfApp:name]) {
        self.activeExternalApp = name;
        dispatch_async(dispatch_get_main_queue(), ^{
            [self pushContextAppToJS:name];
        });
    }
}

- (NSString *)effectiveSurfaceString {
    if ([self.surfaceMode isEqualToString:@"dark"]) return @"dark";
    if ([self.surfaceMode isEqualToString:@"light"]) return @"light";
    NSString *style = [[NSUserDefaults standardUserDefaults] stringForKey:@"AppleInterfaceStyle"];
    return ([style isKindOfClass:[NSString class]] && [[style lowercaseString] containsString:@"dark"]) ? @"dark" : @"light";
}

- (void)pushAppearanceToJS {
    NSString *sf = [self effectiveSurfaceString];
    [self evalJS:[NSString stringWithFormat:@"window.__jarvis && window.__jarvis.setSurface('%@');", sf]];
}

- (void)onSystemAppearanceChanged:(NSNotification *)note {
    (void)note;
    dispatch_async(dispatch_get_main_queue(), ^{
        [self pushAppearanceToJS];
    });
}

- (void)showExistingPanel:(NSNotification *)note {
    (void)note;
    [self settlePanelIntoVisibleScreenAnimated:NO];
    if (self.rendererExits > 2) {
        self.rendererExits = 0;
        [self.webView reload];
    }
    [self.panel orderFrontRegardless];
    [self updateMousePassthrough];
}

- (void)enforceSingleInstance {
    // Hold a separate, per-user lock until process exit. PID files are for
    // discovery only: a stale PID may already belong to an unrelated app.
    NSString *cacheDir = [NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot"];
    [[NSFileManager defaultManager] createDirectoryAtPath:cacheDir withIntermediateDirectories:YES attributes:nil error:nil];
    NSString *lockPath = [cacheDir stringByAppendingPathComponent:@"jarvis_hud.lock"];
    int fd = open(lockPath.fileSystemRepresentation, O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0) exit(EXIT_FAILURE);
    if (flock(fd, LOCK_EX | LOCK_NB) != 0) {
        if (errno != EWOULDBLOCK) exit(EXIT_FAILURE);
        [[NSDistributedNotificationCenter defaultCenter] postNotificationName:@"com.omnipilot.jarvis.show"
                                                                      object:nil userInfo:nil deliverImmediately:YES];
        exit(EXIT_SUCCESS);
    }
    [[NSDistributedNotificationCenter defaultCenter] addObserver:self selector:@selector(showExistingPanel:)
        name:@"com.omnipilot.jarvis.show" object:nil suspensionBehavior:NSNotificationSuspensionBehaviorDeliverImmediately];
    NSString *myPid = [NSString stringWithFormat:@"%d\n", (int)getpid()];
    [myPid writeToFile:self.pidFilePath atomically:YES encoding:NSUTF8StringEncoding error:nil];
    NSString *cachePidPath = [NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot/jarvis_hud.pid"];
    [myPid writeToFile:cachePidPath atomically:YES encoding:NSUTF8StringEncoding error:nil];
}

- (void)setupEditMenu {
    NSMenu *mainMenu = [[NSMenu alloc] initWithTitle:@"MainMenu"];
    NSMenuItem *appItem = [[NSMenuItem alloc] initWithTitle:@"OmniJarvisHUD" action:nil keyEquivalent:@""];
    NSMenu *appMenu = [[NSMenu alloc] initWithTitle:@"OmniJarvisHUD"];
    [appMenu addItemWithTitle:@"退出天枢" action:@selector(terminate:) keyEquivalent:@"q"];
    [appItem setSubmenu:appMenu];
    [mainMenu addItem:appItem];

    NSMenuItem *editItem = [[NSMenuItem alloc] initWithTitle:@"Edit" action:nil keyEquivalent:@""];
    NSMenu *editMenu = [[NSMenu alloc] initWithTitle:@"Edit"];
    [editMenu addItemWithTitle:@"Undo" action:@selector(undo:) keyEquivalent:@"z"];
    [editMenu addItemWithTitle:@"Redo" action:@selector(redo:) keyEquivalent:@"Z"];
    [editMenu addItem:[NSMenuItem separatorItem]];
    [editMenu addItemWithTitle:@"Cut" action:@selector(cut:) keyEquivalent:@"x"];
    [editMenu addItemWithTitle:@"Copy" action:@selector(copy:) keyEquivalent:@"c"];
    [editMenu addItemWithTitle:@"Paste" action:@selector(paste:) keyEquivalent:@"v"];
    [editMenu addItemWithTitle:@"Select All" action:@selector(selectAll:) keyEquivalent:@"a"];
    [editItem setSubmenu:editMenu];
    [mainMenu addItem:editItem];
    [NSApp setMainMenu:mainMenu];
}

- (void)setupStatusBarMenu {
    self.statusItem = [[NSStatusBar systemStatusBar] statusItemWithLength:NSVariableStatusItemLength];
    if (self.statusItem.button) {
        self.statusItem.button.title = @"✦";
        self.statusItem.button.toolTip = @"天枢 · TIANSHU 悬浮星核 (⌥Space 召唤 · 按住右Option工位对讲)";
    }
    NSMenu *menu = [[NSMenu alloc] initWithTitle:@"天枢 · TIANSHU"];
    [menu addItemWithTitle:@"唤出 / 对话 (⌥Space)" action:@selector(menuSummon:) keyEquivalent:@""];
    [menu addItemWithTitle:@"一键看屏诊断" action:@selector(menuScreenQA:) keyEquivalent:@""];
    [menu addItemWithTitle:@"🎯 真屏安全演练 (零点击画圈)" action:@selector(menuDryRun:) keyEquivalent:@""];
    [menu addItemWithTitle:@"归位磁堆到右下角" action:@selector(menuRecenter:) keyEquivalent:@""];
    [menu addItemWithTitle:@"开启 / 停止端侧语音" action:@selector(menuToggleVoice:) keyEquivalent:@""];
    [menu addItem:[NSMenuItem separatorItem]];
    [menu addItemWithTitle:@"🎙 录入 / 重录主人声纹 (5句认主)" action:@selector(menuEnrollVoiceprint:) keyEquivalent:@""];
    [menu addItemWithTitle:@"🛡 声纹认主：开启 / 关闭" action:@selector(menuToggleVoiceprint:) keyEquivalent:@""];
    [menu addItemWithTitle:@"认主严格度：宽松 (0.46)" action:@selector(menuVpRelaxed:) keyEquivalent:@""];
    [menu addItemWithTitle:@"认主严格度：标准 (0.54)" action:@selector(menuVpStandard:) keyEquivalent:@""];
    [menu addItemWithTitle:@"认主严格度：严格 (0.62)" action:@selector(menuVpStrict:) keyEquivalent:@""];
    [menu addItemWithTitle:@"清除已录声纹" action:@selector(menuClearVoiceprint:) keyEquivalent:@""];
    [menu addItem:[NSMenuItem separatorItem]];
    [menu addItemWithTitle:@"🎧 会议系统音听觉：开启 / 关闭" action:@selector(menuToggleSysAudio:) keyEquivalent:@""];
    [menu addItemWithTitle:@"🎩 播报人设：务实极简 ↔ 电影管家" action:@selector(menuTogglePersona:) keyEquivalent:@""];
    [menu addItemWithTitle:@"👁 取消全部后台盯屏哨兵" action:@selector(menuCancelWatches:) keyEquivalent:@""];
    [menu addItem:[NSMenuItem separatorItem]];
    [menu addItemWithTitle:@"外观：自动适配桌面" action:@selector(menuSurfaceAuto:) keyEquivalent:@""];
    [menu addItemWithTitle:@"外观：深色黑曜晶" action:@selector(menuSurfaceDark:) keyEquivalent:@""];
    [menu addItemWithTitle:@"外观：浅色清透冰晶" action:@selector(menuSurfaceLight:) keyEquivalent:@""];
    [menu addItem:[NSMenuItem separatorItem]];
    [menu addItemWithTitle:@"光谱：冰青暖金" action:@selector(menuThemeHybrid:) keyEquivalent:@""];
    [menu addItemWithTitle:@"光谱：纯熔金" action:@selector(menuThemeGold:) keyEquivalent:@""];
    [menu addItemWithTitle:@"光谱：电青弧光" action:@selector(menuThemeCyan:) keyEquivalent:@""];
    [menu addItemWithTitle:@"光谱：量子绿 (Cyber)" action:@selector(menuThemeCyber:) keyEquivalent:@""];
    [menu addItem:[NSMenuItem separatorItem]];
    [menu addItemWithTitle:@"打开天枢 (TIANSHU) 主控制台" action:@selector(menuOpenConsole:) keyEquivalent:@""];
    [menu addItemWithTitle:@"打开最近时间轴战报" action:@selector(menuOpenReport:) keyEquivalent:@""];
    [menu addItemWithTitle:@"紧急停止当前任务 (ABORT)" action:@selector(menuStop:) keyEquivalent:@""];
    [menu addItemWithTitle:@"显示 / 隐藏悬浮星核" action:@selector(menuToggleVisible:) keyEquivalent:@""];
    [menu addItemWithTitle:@"完全退出天枢" action:@selector(menuQuit:) keyEquivalent:@""];
    self.statusItem.menu = menu;
}

- (void)registerGlobalHotkeys {
    EventTypeSpec spec;
    spec.eventClass = kEventClassKeyboard;
    spec.eventKind = kEventHotKeyPressed;
    InstallApplicationEventHandler(&hotKeyCallback, 1, &spec, NULL, NULL);

    // Primary: Option + Space (zero-TCC global hotkey across all macOS apps!)
    EventHotKeyID id1 = { 'JRV1', 1 };
    RegisterEventHotKey(kVK_Space, optionKey, id1, GetApplicationEventTarget(), 0, &_hotKeyOptSpace);

    // Secondary alias: Cmd + Shift + J
    EventHotKeyID id2 = { 'JRV2', 2 };
    RegisterEventHotKey(kVK_ANSI_J, cmdKey | shiftKey, id2, GetApplicationEventTarget(), 0, &_hotKeyCmdShiftJ);
}

- (void)handleGlobalHotkey {
    NSString *ctx = [self frontmostContextAppName];
    [self pushAppearanceToJS];
    if (!self.panel.isVisible) {
        [self showExistingPanel:nil];
        if (self.enrolling || self.isBusy || self.activeGuiRunCached) return;
    }
    // Latch 22s hands-free follow-up window immediately on hotkey summon too!
    self.followUpUntil = [[NSDate date] timeIntervalSince1970] + 22.0;
    self.bareWakeAcked = YES;
    NSString *escaped = [[ctx stringByReplacingOccurrencesOfString:@"\\" withString:@"\\\\"]
                         stringByReplacingOccurrencesOfString:@"'" withString:@"\\'"];
    [self evalJS:[NSString stringWithFormat:@"window.__jarvis && window.__jarvis.toggleFromHotkey('%@');", escaped]];
}

#pragma mark - Status Bar Menu Actions

- (void)menuSummon:(id)sender { (void)sender; [self handleGlobalHotkey]; }
- (void)menuScreenQA:(id)sender {
    (void)sender;
    [self refreshFrontmostContextAppAndPush];
    if (!self.panel.isVisible) [self.panel orderFrontRegardless];
    [self evalJS:@"window.__jarvis && window.__jarvis.triggerScreenQA();"];
}
- (void)menuRecenter:(id)sender {
    (void)sender;
    NSRect vf = [[NSScreen mainScreen] visibleFrame];
    self.coreCenter = NSMakePoint(NSMaxX(vf) - 135.0, NSMinY(vf) + 185.0);
    NSRect f = [self frameForExpanded:self.isExpanded];
    [self.panel setFrame:f display:YES];
    [self syncPanelSide];
    [self.panel orderFrontRegardless];
    [self updateMousePassthrough];
    [self savePositionAndPrefs];
}
- (void)menuToggleVoice:(id)sender { (void)sender; [self toggleVoiceDaemon:!self.voiceRunningCached]; }
- (void)menuEnrollVoiceprint:(id)sender { (void)sender; [self startVoiceprintEnrollment]; }
- (void)menuToggleVoiceprint:(id)sender {
    (void)sender;
    if (!self.vpEnrolled) {
        [self startVoiceprintEnrollment];
    } else {
        [self setVoiceprintConfigEnabled:@(!self.vpEnabled) mode:nil];
    }
}
- (void)menuVpRelaxed:(id)sender { (void)sender; [self setVoiceprintConfigEnabled:nil mode:@"relaxed"]; }
- (void)menuVpStandard:(id)sender { (void)sender; [self setVoiceprintConfigEnabled:nil mode:@"standard"]; }
- (void)menuVpStrict:(id)sender { (void)sender; [self setVoiceprintConfigEnabled:nil mode:@"strict"]; }
- (void)menuClearVoiceprint:(id)sender { (void)sender; [self clearVoiceprintProfile]; }
- (void)menuSurfaceAuto:(id)sender { (void)sender; self.surfaceMode = @"auto"; [self pushAppearanceToJS]; [self savePositionAndPrefs]; }
- (void)menuSurfaceDark:(id)sender { (void)sender; self.surfaceMode = @"dark"; [self pushAppearanceToJS]; [self savePositionAndPrefs]; }
- (void)menuSurfaceLight:(id)sender { (void)sender; self.surfaceMode = @"light"; [self pushAppearanceToJS]; [self savePositionAndPrefs]; }
- (void)menuThemeHybrid:(id)sender { (void)sender; self.themeName = @"hybrid"; [self evalJS:@"window.__jarvis && window.__jarvis.setTheme('hybrid');"]; [self savePositionAndPrefs]; }
- (void)menuThemeGold:(id)sender { (void)sender; self.themeName = @"gold"; [self evalJS:@"window.__jarvis && window.__jarvis.setTheme('gold');"]; [self savePositionAndPrefs]; }
- (void)menuThemeCyan:(id)sender { (void)sender; self.themeName = @"cyan"; [self evalJS:@"window.__jarvis && window.__jarvis.setTheme('cyan');"]; [self savePositionAndPrefs]; }
- (void)menuThemeCyber:(id)sender { (void)sender; self.themeName = @"cyber"; [self evalJS:@"window.__jarvis && window.__jarvis.setTheme('cyber');"]; [self savePositionAndPrefs]; }
- (void)menuDryRun:(id)sender {
    (void)sender;
    if (!self.panel.isVisible) [self.panel orderFrontRegardless];
    [self dispatchJarvisTurn:@"真屏安全演练一下" speak:self.ttsEnabled];
}
- (void)menuToggleSysAudio:(id)sender {
    (void)sender;
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSDictionary *st = [self sendDaemonRPC:@{@"op": @"sys-audio-status"} timeoutSec:4];
        BOOL running = [st[@"running"] boolValue];
        NSDictionary *res = [self sendDaemonRPC:@{@"op": (running ? @"sys-audio-stop" : @"sys-audio-start")} timeoutSec:8];
        dispatch_async(dispatch_get_main_queue(), ^{
            BOOL nowRun = [res[@"running"] boolValue];
            NSString *msg = nowRun
                ? @"🎧 会议系统音频听觉已开启：端侧滚动记录最近 5 分钟字幕（不留录音），随时可问「刚才会议讲了什么」。"
                : (running ? @"🎧 会议系统音频听觉已关闭（恢复 0% CPU）。" : [NSString stringWithFormat:@"系统音频听觉未能启动：%@", res[@"error"] ?: @"请检查屏幕录制与语音识别权限"]);
            if (!self.panel.isVisible) [self.panel orderFrontRegardless];
            [self emitJSCall:@"onState" dict:@{@"state": @"speaking", @"kicker": @"TIANSHU · SYS AUDIO", @"text": msg, @"sub": @"仅存 5 分钟内存文字字幕 · 零录音落盘"}];
            [self.collapseTimer invalidate];
            self.collapseTimer = [NSTimer scheduledTimerWithTimeInterval:3.4 repeats:NO block:^(NSTimer * _Nonnull t) { (void)t; [self emitJSCall:@"onState" dict:@{@"state": @"idle"}]; }];
        });
    });
}
- (void)menuTogglePersona:(id)sender {
    (void)sender;
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSDictionary *cur = [self sendDaemonRPC:@{@"op": @"jarvis-persona"} timeoutSec:4];
        NSString *p = [cur[@"persona"] isEqualToString:@"butler"] ? @"pragmatic" : @"butler";
        [self sendDaemonRPC:@{@"op": @"jarvis-persona", @"persona": p} timeoutSec:5];
        dispatch_async(dispatch_get_main_queue(), ^{
            NSString *msg = [p isEqualToString:@"butler"]
                ? @"🎩 已切换为「电影管家」人设（先生，随时为您效劳）。"
                : @"⚡ 已切换为「务实极简」人设（直给结论，不废话）。";
            if (!self.panel.isVisible) [self.panel orderFrontRegardless];
            [self emitJSCall:@"onState" dict:@{@"state": @"speaking", @"kicker": @"TIANSHU · PERSONA", @"text": msg, @"sub": @"播报音色与口吻已同步更新"}];
            [self.collapseTimer invalidate];
            self.collapseTimer = [NSTimer scheduledTimerWithTimeInterval:2.6 repeats:NO block:^(NSTimer * _Nonnull t) { (void)t; [self emitJSCall:@"onState" dict:@{@"state": @"idle"}]; }];
        });
    });
}
- (void)menuCancelWatches:(id)sender {
    (void)sender;
    [self dispatchJarvisTurn:@"取消全部盯屏" speak:self.ttsEnabled];
}
- (void)menuOpenConsole:(id)sender { (void)sender; [[NSWorkspace sharedWorkspace] openURL:[NSURL fileURLWithPath:@"/Applications/OmniPilot.app"]]; }
- (void)menuOpenReport:(id)sender {
    (void)sender;
    NSString *ptr = [NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot/last_report.txt"];
    NSString *raw = [NSString stringWithContentsOfFile:ptr encoding:NSUTF8StringEncoding error:nil];
    NSString *path = [(raw ?: @"") stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (path.length > 0 && [[NSFileManager defaultManager] fileExistsAtPath:path]) {
        [[NSWorkspace sharedWorkspace] openURL:[NSURL fileURLWithPath:path]];
        return;
    }
    if (!self.panel.isVisible) [self.panel orderFrontRegardless];
    [self emitJSCall:@"onState" dict:@{@"state": @"speaking", @"kicker": @"TIANSHU · REPORT", @"text": @"暂无可打开的时间轴战报", @"sub": @"先执行一次任务生成战报 HTML 后再试"}];
    [self.collapseTimer invalidate];
    self.collapseTimer = [NSTimer scheduledTimerWithTimeInterval:2.6 repeats:NO block:^(NSTimer * _Nonnull t) { (void)t; [self emitJSCall:@"onState" dict:@{@"state": @"idle"}]; }];
}
- (void)menuStop:(id)sender {
    (void)sender;
    NSString *steerPath = [NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot/steer.jsonl"];
    NSString *line = [NSString stringWithFormat:@"{\"command\":\"abort\",\"raw_text\":\"hud_menu_estop\",\"ts\":%.3f}\n",
                      [[NSDate date] timeIntervalSince1970]];
    [[NSFileManager defaultManager] createDirectoryAtPath:[steerPath stringByDeletingLastPathComponent] withIntermediateDirectories:YES attributes:nil error:nil];
    if ([[NSFileManager defaultManager] fileExistsAtPath:steerPath]) {
        NSFileHandle *fh = [NSFileHandle fileHandleForWritingAtPath:steerPath];
        if (fh) {
            [fh seekToEndOfFile];
            NSData *d = [line dataUsingEncoding:NSUTF8StringEncoding];
            if (d) [fh writeData:d];
            [fh closeFile];
        } else {
            [line writeToFile:steerPath atomically:YES encoding:NSUTF8StringEncoding error:nil];
        }
    } else {
        [line writeToFile:steerPath atomically:YES encoding:NSUTF8StringEncoding error:nil];
    }
    if (self.activeRunLockPath.length > 0) {
        [[NSFileManager defaultManager] removeItemAtPath:self.activeRunLockPath error:nil];
    }
    if (!self.panel.isVisible) [self.panel orderFrontRegardless];
    [self emitJSCall:@"onState" dict:@{@"state": @"speaking", @"kicker": @"TIANSHU · ABORT", @"text": @"已触发急停 (ABORT)，动作队列已清空", @"sub": @"如需继续执行，请重新发起指令"}];
    [self.collapseTimer invalidate];
    self.collapseTimer = [NSTimer scheduledTimerWithTimeInterval:2.4 repeats:NO block:^(NSTimer * _Nonnull t) { (void)t; [self emitJSCall:@"onState" dict:@{@"state": @"idle"}]; }];
}
- (void)menuToggleVisible:(id)sender {
    (void)sender;
    if (!self.panel.isVisible) {
        [self showExistingPanel:nil];
        return;
    }
    self.lastCoreClickTs = 0;
    if (self.isExpanded && !self.enrolling && !self.isBusy && !self.activeGuiRunCached) {
        [self evalJS:@"window.__jarvis && window.__jarvis.dismissPopover();"];
        [self applyExpanded:NO focusInput:NO];
        self.followUpUntil = 0;
        self.wakeLatched = self.bareWakeAcked = NO;
        self.pendingCmdText = @"";
        self.pendingCmdDispatched = NO;
    }
    [self.panel orderOut:nil];
}
- (void)menuQuit:(id)sender {
    (void)sender;
    for (NSRunningApplication *app in [NSRunningApplication runningApplicationsWithBundleIdentifier:@"com.omnipilot.desktop"]) {
        [app terminate];
    }
    [NSApp terminate:nil];
}

#pragma mark - Position & Preferences

- (void)loadSavedPositionAndPrefs {
    NSRect vf = [[NSScreen mainScreen] visibleFrame];
    self.coreCenter = NSMakePoint(NSMaxX(vf) - 135.0, NSMinY(vf) + 185.0);
    self.ttsEnabled = YES;
    self.voiceDesired = YES;
    self.themeName = @"hybrid";
    self.surfaceMode = @"auto";

    NSData *d = [NSData dataWithContentsOfFile:self.posConfigPath];
    if (!d) return;
    NSDictionary *cfg = [NSJSONSerialization JSONObjectWithData:d options:0 error:nil];
    if (![cfg isKindOfClass:[NSDictionary class]]) return;
    if ([cfg[@"cx"] isKindOfClass:[NSNumber class]] && [cfg[@"cy"] isKindOfClass:[NSNumber class]]) {
        CGFloat cx = [cfg[@"cx"] doubleValue];
        CGFloat cy = [cfg[@"cy"] doubleValue];
        BOOL onScreen = NO;
        for (NSScreen *sc in [NSScreen screens]) {
            if (NSPointInRect(NSMakePoint(cx, cy), NSInsetRect(sc.visibleFrame, 20.0, 20.0))) {
                onScreen = YES;
                break;
            }
        }
        if (onScreen) self.coreCenter = NSMakePoint(cx, cy);
    }
    if ([cfg[@"tts"] isKindOfClass:[NSNumber class]]) self.ttsEnabled = [cfg[@"tts"] boolValue];
    if ([cfg[@"voice_desired"] isKindOfClass:[NSNumber class]]) self.voiceDesired = [cfg[@"voice_desired"] boolValue];
    if ([cfg[@"theme"] isKindOfClass:[NSString class]] && [cfg[@"theme"] length] > 0) self.themeName = cfg[@"theme"];
    if ([cfg[@"surface"] isKindOfClass:[NSString class]] && [cfg[@"surface"] length] > 0) self.surfaceMode = cfg[@"surface"];
}

- (void)savePositionAndPrefs {
    NSString *path = [self.posConfigPath copy];
    if (path.length == 0) return;
    NSDictionary *cfg = @{
        @"cx": @(round(self.coreCenter.x)),
        @"cy": @(round(self.coreCenter.y)),
        @"tts": @(self.ttsEnabled),
        @"voice_desired": @(self.voiceDesired),
        @"theme": self.themeName ?: @"hybrid",
        @"surface": self.surfaceMode ?: @"auto",
    };
    // Serialize snapshots so a slow drag write cannot replace a newer theme or voice choice.
    dispatch_async(self.positionQueue, ^{
        NSString *dir = [path stringByDeletingLastPathComponent];
        [[NSFileManager defaultManager] createDirectoryAtPath:dir withIntermediateDirectories:YES attributes:nil error:nil];
        NSData *d = [NSJSONSerialization dataWithJSONObject:cfg options:NSJSONWritingPrettyPrinted error:nil];
        if (d) [d writeToFile:path atomically:YES];
    });
}

- (NSScreen *)screenForPoint:(NSPoint)pt {
    for (NSScreen *sc in [NSScreen screens]) {
        if (NSPointInRect(pt, sc.frame)) return sc;
    }
    return [NSScreen mainScreen];
}

- (NSPoint)clampedCoreCenter:(NSPoint)rawCenter forScreen:(NSScreen *)sc {
    NSRect vf = (sc ?: [NSScreen mainScreen]).visibleFrame;
    // Leave room for the full 232 pt card including its border on expansion.
    CGFloat minCx = NSMinX(vf) + 82.0;
    CGFloat maxCx = NSMaxX(vf) - 82.0;
    CGFloat marginY = MIN(kCoreBoxSize * 0.5, NSHeight(vf) * 0.5);
    CGFloat minCy = NSMinY(vf) + marginY;
    CGFloat maxCy = NSMaxY(vf) - marginY;
    return NSMakePoint(
        round(MAX(minCx, MIN(maxCx, rawCenter.x))),
        round(MAX(minCy, MIN(maxCy, rawCenter.y)))
    );
}

- (void)syncPanelSide {
    self.lensViewportRect = NSZeroRect;
    [self evalJS:[NSString stringWithFormat:@"window.__jarvis && window.__jarvis.setSide('%@');", self.sideIsLeft ? @"left" : @"right"]];
}

- (void)applicationDidChangeScreenParameters:(NSNotification *)notification {
    (void)notification;
    if (!self.panel || self.coreDragActive || self.cardDragActive) return;
    [self settlePanelIntoVisibleScreenAnimated:NO];
    [self updateMousePassthrough];
}

- (void)flipSideSilentlyTo:(BOOL)nowLeft {
    if (nowLeft == self.sideIsLeft) return;
    NSPoint pinned = self.coreCenter;
    self.sideIsLeft = nowLeft;
    CGFloat nx = nowLeft
        ? (pinned.x - kCoreBoxSize * 0.5)
        : (pinned.x + kCoreBoxSize * 0.5 - kExpandedWidth);
    CGFloat ny = pinned.y - kCoreBoxSize * 0.5;
    // Brief atomic hide across the 2-frame WKWebView WebContent commit eliminates any 434px ghost flash on side flip!
    self.panel.alphaValue = 0.0;
    [self.panel setFrameOrigin:NSMakePoint(round(nx), round(ny))];
    [self syncPanelSide];
    __weak typeof(self) weakSelf = self;
    dispatch_after(dispatch_time(DISPATCH_TIME_NOW, (int64_t)(0.035 * NSEC_PER_SEC)), dispatch_get_main_queue(), ^{
        JarvisHUDApp *strongSelf = weakSelf;
        if (!strongSelf) return;
        [NSAnimationContext runAnimationGroup:^(NSAnimationContext * _Nonnull ctx) {
            ctx.duration = 0.08;
            [[strongSelf.panel animator] setAlphaValue:1.0];
        } completionHandler:^{
            [strongSelf updateMousePassthrough];
        }];
    });
}

- (void)updateCoreCenterFromCurrentFrame {
    NSRect f = self.panel.frame;
    CGFloat cy = f.origin.y + f.size.height * 0.5;
    CGFloat cx = self.sideIsLeft
        ? (NSMinX(f) + kCoreBoxSize * 0.5)
        : (NSMaxX(f) - kCoreBoxSize * 0.5);
    self.coreCenter = NSMakePoint(round(cx), round(cy));
    // Never flip side mid-drag (would shift panel origin under cursor); flip cleanly on drag release!
    if (self.coreDragActive || self.cardDragActive) {
        return;
    }
    NSScreen *sc = [self screenForPoint:self.coreCenter];
    BOOL nowLeft = (self.coreCenter.x < NSMidX(sc.visibleFrame));
    if (nowLeft != self.sideIsLeft) {
        [self flipSideSilentlyTo:nowLeft];
    }
}

- (NSRect)frameForExpanded:(BOOL)exp {
    (void)exp;
    // Constant-width zero-resize NSPanel (674x240) with 100% click-through outside the 34pt orb when collapsed:
    // eliminates BOTH WindowServer resize flash AND first-click clamp jump (exact 0.0px orb shift)!
    NSScreen *sc = [self screenForPoint:self.coreCenter];
    self.coreCenter = [self clampedCoreCenter:self.coreCenter forScreen:sc];
    self.sideIsLeft = (self.coreCenter.x < NSMidX(sc.visibleFrame));
    CGFloat x = self.sideIsLeft
        ? (self.coreCenter.x - kCoreBoxSize * 0.5)
        : (self.coreCenter.x + kCoreBoxSize * 0.5 - kExpandedWidth);
    CGFloat y = self.coreCenter.y - kCoreBoxSize * 0.5;
    return NSMakeRect(round(x), round(y), kExpandedWidth, kCoreBoxSize);
}

- (void)settlePanelIntoVisibleScreenAnimated:(BOOL)animated {
    NSPoint curCenter = [self currentOrbCenterScreen];
    NSScreen *sc = [self screenForPoint:curCenter];
    NSPoint clamped = [self clampedCoreCenter:curCenter forScreen:sc];
    CGFloat dx = clamped.x - curCenter.x;
    CGFloat dy = clamped.y - curCenter.y;
    if (fabs(dx) < 1.0 && fabs(dy) < 1.0) {
        [self updateCoreCenterFromCurrentFrame];
        return;
    }
    NSRect f = self.panel.frame;
    NSRect dst = NSMakeRect(round(f.origin.x + dx), round(f.origin.y + dy), f.size.width, f.size.height);
    if (animated) {
        [NSAnimationContext runAnimationGroup:^(NSAnimationContext * _Nonnull ctx) {
            ctx.duration = 0.18;
            ctx.timingFunction = [CAMediaTimingFunction functionWithControlPoints:0.22f :1.0f :0.36f :1.0f];
            [[self.panel animator] setFrame:dst display:YES];
        } completionHandler:^{
            [self updateCoreCenterFromCurrentFrame];
            [self savePositionAndPrefs];
            [self updateMousePassthrough];
        }];
    } else {
        [self.panel setFrameOrigin:dst.origin];
        [self updateCoreCenterFromCurrentFrame];
    }
}

- (void)applyExpanded:(BOOL)exp focusInput:(BOOL)focusInput {
    [self.collapseTimer invalidate];
    self.collapseTimer = nil;
    [self.shrinkAfterCollapseTimer invalidate];
    self.shrinkAfterCollapseTimer = nil;
    self.isCollapsing = NO;

    if (exp) {
        NSString *ctx = [self frontmostContextAppName];
        if (ctx.length > 0) {
            NSString *esc = [[ctx stringByReplacingOccurrencesOfString:@"\\" withString:@"\\\\"]
                             stringByReplacingOccurrencesOfString:@"'" withString:@"\\'"];
            [self evalJS:[NSString stringWithFormat:@"window.__jarvis && window.__jarvis.setContextApp('%@');", esc]];
        }
        [self pushAppearanceToJS];
        if (!self.isExpanded) {
            self.lastExpandTs = CACurrentMediaTime();
        }
        self.isExpanded = YES;
        // ZERO NSPanel/WKWebView setFrame on expand -> 0.0px orb shift & 0ms resize flash!
        self.panel.allowKeyFocus = focusInput;
        if (focusInput) {
            [self.panel makeKeyAndOrderFront:nil];
            [NSApp activateIgnoringOtherApps:YES];
        } else {
            [self.panel orderFrontRegardless];
        }
        [self updateMousePassthrough];
        return;
    }

    // Immediate zero-resize collapse: release focus & restore 100% click-through over the fading card instantly!
    self.panel.allowKeyFocus = NO;
    self.isExpanded = NO;
    // A delayed WebKit collapse acknowledgment must not undo a menu hide.
    [self updateMousePassthrough];
}

- (NSPoint)currentOrbCenterScreen {
    NSRect f = self.panel.frame;
    CGFloat orbCx = self.sideIsLeft
        ? (NSMinX(f) + kCoreBoxSize * 0.5)
        : (NSMaxX(f) - kCoreBoxSize * 0.5);
    return NSMakePoint(orbCx, NSMidY(f));
}

- (BOOL)isPointInCore:(NSPoint)mousePt useGrace:(BOOL)useGrace {
    if (!self.panel || !self.panel.isVisible) return NO;
    NSRect f = self.panel.frame;
    if (!NSPointInRect(mousePt, f)) return NO;
    NSPoint oc = [self currentOrbCenterScreen];
    CGFloat dx = mousePt.x - oc.x;
    CGFloat dy = mousePt.y - oc.y;
    CGFloat rad = useGrace ? kCoreHoverGraceRadius : kCoreInteractiveRadius;
    return ((dx * dx + dy * dy) <= (rad * rad));
}

- (NSRect)currentLensScreenRect {
    NSRect f = self.panel.frame;
    NSRect lr = self.lensViewportRect;
    if (lr.size.width > 20.0 && lr.size.height > 20.0) {
        CGFloat sx = f.origin.x + lr.origin.x;
        CGFloat sy = NSMaxY(f) - lr.origin.y - lr.size.height;
        return NSInsetRect(NSMakeRect(sx, sy, lr.size.width, lr.size.height), -4.0, -4.0);
    }
    CGFloat cw = kExpandedWidth - kCoreBoxSize - 24.0;
    CGFloat cx = self.sideIsLeft ? (NSMaxX(f) - cw - 6.0) : (NSMinX(f) + 6.0);
    return NSMakeRect(cx, f.origin.y + 24.0, cw, f.size.height - 48.0);
}

- (BOOL)isPointInLensDragHandle:(NSPoint)mousePt {
    if (!self.isExpanded || self.isCollapsing || self.activeGuiRunCached) return NO;
    NSRect cardRect = [self currentLensScreenRect];
    if (!NSPointInRect(mousePt, cardRect)) return NO;
    // Left title strip of lens header only (strictly excludes right-side icon buttons & input row!)
    NSRect handleRect = NSMakeRect(
        cardRect.origin.x + 6.0,
        NSMaxY(cardRect) - 34.0,
        MAX(40.0, cardRect.size.width - 135.0),
        32.0
    );
    return NSPointInRect(mousePt, handleRect);
}

- (BOOL)isScreenPointInteractive:(NSPoint)mousePt {
    if (!self.panel || !self.panel.isVisible) return NO;
    NSRect f = self.panel.frame;
    if (!NSPointInRect(mousePt, f)) return NO;

    // 1. Tight circular nucleus (kCoreHitRadius=26pt inner heart, kCoreInteractiveRadius=34pt glowing sphere, 40pt hover grace);
    // all outer wispy orbital rings and 240x240 transparent corners pass 100% of clicks to underlying apps!
    if ([self isPointInCore:mousePt useGrace:self.hoveringCore]) {
        return YES;
    }

    // 2. When expanded and not collapsing/busy, ONLY the visible .optical-lens card rect accepts clicks.
    // Zero disk syscalls on mousemove — uses `activeGuiRunCached` refreshed in 50ms pollFiles:!
    if (self.isExpanded && !self.isCollapsing) {
        if (self.isBusy || self.activeGuiRunCached) {
            return NO;
        }
        if (NSPointInRect(mousePt, [self currentLensScreenRect])) {
            return YES;
        }
    }
    return NO;
}

- (void)updateMousePassthrough {
    if (!self.panel) return;
    // Never release mouse capture mid-drag or while a button is held inside the HUD!
    if (self.coreMouseDown || self.coreDragActive || self.cardDragActive ||
        (!self.panel.ignoresMouseEvents && ([NSEvent pressedMouseButtons] != 0))) {
        return;
    }
    NSPoint mousePt = [NSEvent mouseLocation];
    BOOL inCore = [self isPointInCore:mousePt useGrace:self.hoveringCore];
    if (inCore != self.hoveringCore) {
        self.hoveringCore = inCore;
        [self evalJS:[NSString stringWithFormat:@"window.__jarvis && window.__jarvis.setCoreHover(%@);", inCore ? @"true" : @"false"]];
    }
    BOOL shouldIgnore = ![self isScreenPointInteractive:mousePt];
    if (self.panel.ignoresMouseEvents != shouldIgnore) {
        self.panel.ignoresMouseEvents = shouldIgnore;
    }
}

- (void)showOrbContextMenuWithEvent:(NSEvent *)ev {
    NSMenu *menu = [[NSMenu alloc] initWithTitle:@"天枢快捷菜单"];
    [menu addItemWithTitle:@"💬 唤出对话 (⌥Space)" action:@selector(menuSummon:) keyEquivalent:@""];
    [menu addItemWithTitle:@"👁 一键看屏诊断" action:@selector(menuScreenQA:) keyEquivalent:@""];
    [menu addItemWithTitle:@"🖥 打开主控制台" action:@selector(menuOpenConsole:) keyEquivalent:@""];
    [menu addItem:[NSMenuItem separatorItem]];
    [menu addItemWithTitle:@"📍 归位到右下角" action:@selector(menuRecenter:) keyEquivalent:@""];
    [menu addItemWithTitle:@"🌗 切换外观：自动 / 深 / 浅" action:@selector(menuCycleSurface:) keyEquivalent:@""];
    [menu addItemWithTitle:@"✨ 切换磁核光谱" action:@selector(menuCycleTheme:) keyEquivalent:@""];
    [menu addItem:[NSMenuItem separatorItem]];
    [menu addItemWithTitle:@"🙈 隐藏悬浮星核" action:@selector(menuToggleVisible:) keyEquivalent:@""];
    [NSMenu popUpContextMenu:menu withEvent:ev forView:self.webView];
}

- (void)menuCycleSurface:(id)sender {
    (void)sender;
    NSString *next = [self.surfaceMode isEqualToString:@"auto"] ? @"dark" : ([self.surfaceMode isEqualToString:@"dark"] ? @"light" : @"auto");
    self.surfaceMode = next;
    [self pushAppearanceToJS];
    [self savePositionAndPrefs];
}

- (void)menuCycleTheme:(id)sender {
    (void)sender;
    NSArray<NSString *> *order = @[@"hybrid", @"gold", @"cyan", @"cyber"];
    NSUInteger idx = [order indexOfObject:(self.themeName ?: @"hybrid")];
    NSString *next = order[(idx == NSNotFound ? 0 : (idx + 1) % order.count)];
    self.themeName = next;
    [self evalJS:[NSString stringWithFormat:@"window.__jarvis && window.__jarvis.setTheme('%@');", next]];
    [self savePositionAndPrefs];
}

- (void)dismissPopoverIfOutsidePoint:(NSPoint)screenPt {
    if (!self.isExpanded) return;
    if (self.enrolling || self.isBusy || self.activeGuiRunCached) return;
    if (self.coreMouseDown || self.coreDragActive || self.cardDragCandidate || self.cardDragActive) return;
    if ((CACurrentMediaTime() - self.lastExpandTs) < 0.18) return;
    if ([self isPointInCore:screenPt useGrace:YES]) return;
    if (NSPointInRect(screenPt, [self currentLensScreenRect])) return;

    self.followUpUntil = 0.0;
    self.wakeLatched = NO;
    self.bareWakeAcked = NO;
    self.pendingCmdText = @"";
    self.pendingCmdDispatched = NO;
    [self evalJS:@"window.__jarvis && window.__jarvis.dismissPopover();"];
    [self applyExpanded:NO focusInput:NO];
}

- (NSEvent *)handleNativeMouseEvent:(NSEvent *)ev isLocal:(BOOL)isLocal {
    if (!ev || !self.panel || !self.panel.isVisible) return ev;
    NSEventType type = ev.type;
    NSPoint screenPt = [NSEvent mouseLocation];

    // Native macOS popover click-outside auto-dismiss (works across all apps & transparent blank space!)
    if (!isLocal && (type == NSEventTypeLeftMouseDown || type == NSEventTypeRightMouseDown)) {
        [self dismissPopoverIfOutsidePoint:screenPt];
        return ev;
    }

    if (isLocal && type == NSEventTypeRightMouseDown) {
        if (ev.window == self.panel && [self isPointInCore:screenPt useGrace:YES]) {
            [self showOrbContextMenuWithEvent:ev];
            return nil;
        }
        if (ev.window == self.panel) {
            [self dismissPopoverIfOutsidePoint:screenPt];
        }
        return ev;
    }

    if (isLocal && type == NSEventTypeLeftMouseDown) {
        if (ev.window != self.panel) {
            return ev;
        }
        if ([self isPointInCore:screenPt useGrace:self.hoveringCore]) {
            self.coreMouseDown = YES;
            self.coreDragActive = NO;
            self.cardDragCandidate = NO;
            self.cardDragActive = NO;
            self.dragStartMouse = screenPt;
            self.dragLastMouse = screenPt;
            self.dragStartOrigin = self.panel.frame.origin;
            self.panel.ignoresMouseEvents = NO;
            [self evalJS:@"window.__jarvis && window.__jarvis.setCorePressed(true);"];
            return nil;
        }
        if ([self isPointInLensDragHandle:screenPt]) {
            self.cardDragCandidate = YES;
            self.cardDragActive = NO;
            self.dragStartMouse = screenPt;
            self.dragLastMouse = screenPt;
            self.dragStartOrigin = self.panel.frame.origin;
            return ev;
        }
        if (!NSPointInRect(screenPt, [self currentLensScreenRect])) {
            [self dismissPopoverIfOutsidePoint:screenPt];
        }
        [self updateMousePassthrough];
        return ev;
    }

    if (type == NSEventTypeLeftMouseDragged) {
        if (self.coreMouseDown || self.cardDragCandidate || self.cardDragActive) {
            CGFloat dx = screenPt.x - self.dragStartMouse.x;
            CGFloat dy = screenPt.y - self.dragStartMouse.y;
            CGFloat dist = hypot(dx, dy);
            if (self.coreMouseDown && !self.coreDragActive && dist >= 5.0) {
                self.coreDragActive = YES;
                [self.collapseTimer invalidate];
                self.collapseTimer = nil;
                [self evalJS:@"window.__jarvis && window.__jarvis.setCoreDragging(true);"];
            } else if (self.cardDragCandidate && !self.cardDragActive && dist >= 5.0) {
                self.cardDragActive = YES;
                [self.collapseTimer invalidate];
                self.collapseTimer = nil;
            }
            if (self.coreDragActive || self.cardDragActive) {
                NSPoint newOrigin = NSMakePoint(round(self.dragStartOrigin.x + dx), round(self.dragStartOrigin.y + dy));
                [self.panel setFrameOrigin:newOrigin];
                self.nativeDragEventsCount += 1;
                [self updateCoreCenterFromCurrentFrame];

                // 60Hz physical inertia velocity push to 3D orb
                NSTimeInterval nowT = CACurrentMediaTime();
                if ((nowT - self.dragLastVelPushTs) >= 0.016) {
                    CGFloat vx = MAX(-40.0, MIN(40.0, screenPt.x - self.dragLastMouse.x));
                    CGFloat vy = MAX(-40.0, MIN(40.0, screenPt.y - self.dragLastMouse.y));
                    self.dragLastMouse = screenPt;
                    self.dragLastVelPushTs = nowT;
                    [self evalJS:[NSString stringWithFormat:@"window.__jarvis && window.__jarvis.setDragTilt(%.2f, %.2f);", vx, vy]];
                }
                return nil;
            }
        }
        [self updateMousePassthrough];
        return ev;
    }

    if (type == NSEventTypeLeftMouseUp) {
        if (self.coreMouseDown) {
            BOOL wasDrag = self.coreDragActive;
            self.coreMouseDown = NO;
            self.coreDragActive = NO;
            [self evalJS:@"window.__jarvis && window.__jarvis.setCorePressed(false); window.__jarvis && window.__jarvis.setCoreDragging(false);"];
            if (wasDrag) {
                self.lastCoreClickTs = 0;
                [self updateCoreCenterFromCurrentFrame];
                [self settlePanelIntoVisibleScreenAnimated:YES];
                [self savePositionAndPrefs];
            } else {
                // Respond on the first click, using the user's system interval for a double click.
                NSTimeInterval nowT = CACurrentMediaTime();
                if (self.lastCoreClickTs > 0.0 && (nowT - self.lastCoreClickTs) <= [NSEvent doubleClickInterval]) {
                    self.lastCoreClickTs = 0.0;
                    [self evalJS:@"window.__jarvis && window.__jarvis.closeWhisper();"];
                    [[NSWorkspace sharedWorkspace] openURL:[NSURL fileURLWithPath:@"/Applications/OmniPilot.app"]];
                } else {
                    self.lastCoreClickTs = nowT;
                    [self evalJS:@"window.__jarvis && window.__jarvis.onNativeCoreTap();"];
                }
            }
            [self updateMousePassthrough];
            return nil;
        }
        if (self.cardDragCandidate || self.cardDragActive) {
            BOOL wasCardDrag = self.cardDragActive;
            self.cardDragCandidate = NO;
            self.cardDragActive = NO;
            if (wasCardDrag) {
                [self updateCoreCenterFromCurrentFrame];
                [self settlePanelIntoVisibleScreenAnimated:YES];
                [self savePositionAndPrefs];
                [self updateMousePassthrough];
                return nil;
            }
        }
        [self updateMousePassthrough];
        return ev;
    }

    [self updateMousePassthrough];
    return ev;
}

- (void)evalJS:(NSString *)js {
    if (!self.webView || js.length == 0) return;
    dispatch_async(dispatch_get_main_queue(), ^{
        [self.webView evaluateJavaScript:js completionHandler:nil];
    });
}

- (void)emitJSCall:(NSString *)fnName dict:(NSDictionary *)dict {
    if (!dict) return;
    NSData *d = [NSJSONSerialization dataWithJSONObject:dict options:0 error:nil];
    if (!d) return;
    NSString *json = [[NSString alloc] initWithData:d encoding:NSUTF8StringEncoding];
    NSString *js = [NSString stringWithFormat:@"window.__jarvis && window.__jarvis.%@(%@);", fnName, json];
    [self evalJS:js];
}

#pragma mark - Self-Healing AF_UNIX Warm Daemon RPC

- (NSDictionary *)sendDaemonRPC:(NSDictionary *)payload timeoutSec:(int)timeoutSec {
    int fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return nil;

    struct timeval tv;
    tv.tv_sec = timeoutSec;
    tv.tv_usec = 0;
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    struct sockaddr_un addr;
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    strncpy(addr.sun_path, self.sockPath.UTF8String, sizeof(addr.sun_path) - 1);

    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
        close(fd);
        return nil;
    }

    NSData *reqData = [NSJSONSerialization dataWithJSONObject:payload options:0 error:nil];
    if (!reqData) { close(fd); return nil; }
    NSMutableData *wire = [NSMutableData dataWithData:reqData];
    [wire appendBytes:"\n" length:1];

    const uint8_t *bytes = wire.bytes;
    size_t total = wire.length, sent = 0;
    while (sent < total) {
        ssize_t n = write(fd, bytes + sent, total - sent);
        if (n <= 0) { close(fd); return nil; }
        sent += (size_t)n;
    }

    NSMutableData *respBuf = [NSMutableData data];
    uint8_t chunk[4096];
    for (;;) {
        ssize_t n = read(fd, chunk, sizeof(chunk));
        if (n <= 0) break;
        [respBuf appendBytes:chunk length:(NSUInteger)n];
        if (memchr(chunk, '\n', (size_t)n) != NULL) break;
        if (respBuf.length > 512 * 1024) break;
    }
    close(fd);
    id obj = respBuf.length ? [NSJSONSerialization JSONObjectWithData:respBuf options:0 error:nil] : nil;
    if ([obj isKindOfClass:[NSDictionary class]]) return obj;
    // Do not submit a group request a second time after losing the reply.
    if ([payload[@"op"] isEqual:@"jarvis-turn"] && [payload[@"utterance"] containsString:@"群"]) {
        return @{@"ok": @NO, @"status": @"REVIEW", @"route": @"REVIEW",
                 @"reply": @"未收到群聊任务的执行结果。请先检查聊天记录和草稿，避免重复发送。"};
    }
    return nil;
}

- (BOOL)ensureDaemonRunning {
    // Transparently wake warm omni_daemon if it auto-exited after 30m idle (zero "OFFLINE" dead ends!)
    NSString *py = [self resolvePythonBin];
    NSString *wb = [self resolveWorkbenchScript];
    NSTask *t = [[NSTask alloc] init];
    t.executableURL = [NSURL fileURLWithPath:py];
    t.arguments = @[wb, @"daemon", @"start"];
    t.standardOutput = [NSFileHandle fileHandleWithNullDevice];
    t.standardError = [NSFileHandle fileHandleWithNullDevice];
    @try {
        [t launchAndReturnError:nil];
        [t waitUntilExit];
    } @catch (NSException *e) {
        (void)e;
        return NO;
    }
    return ([self sendDaemonRPC:@{@"op": @"ping"} timeoutSec:3] != nil);
}

- (void)toggleVoiceDaemon:(BOOL)enable {
    self.voiceDesired = enable;
    [self savePositionAndPrefs];
    NSString *py = [self resolvePythonBin];
    NSString *wb = [self resolveWorkbenchScript];
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
        NSTask *t = [[NSTask alloc] init];
        t.executableURL = [NSURL fileURLWithPath:py];
        t.arguments = @[wb, @"voice-daemon", enable ? @"start" : @"stop"];
        t.standardOutput = [NSFileHandle fileHandleWithNullDevice];
        t.standardError = [NSFileHandle fileHandleWithNullDevice];
        @try { [t launchAndReturnError:nil]; [t waitUntilExit]; } @catch (NSException *e) { (void)e; }
        self.lastVoiceStatusCheck = 0;
        dispatch_async(dispatch_get_main_queue(), ^{ [self refreshVoiceDaemonBadgeIfNeeded]; });
    });
}

- (void)ensureVoiceDaemonIfInstalled {
    // Only auto-start if user wants voice AND OmniPilotVoice.app is already installed/authorized (zero surprise popups for new users!)
    if (!self.voiceDesired) return;
    NSString *voiceApp = [NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot/OmniPilotVoice.app"];
    if (![[NSFileManager defaultManager] fileExistsAtPath:voiceApp]) return;
    NSString *vPidPath = [NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot/voice_daemon.pid"];
    NSString *pidStr = [NSString stringWithContentsOfFile:vPidPath encoding:NSUTF8StringEncoding error:nil];
    if (pidStr.length > 0) {
        pid_t p = (pid_t)[pidStr intValue];
        if (p > 1 && kill(p, 0) == 0) return;
    }
    NSString *py = [self resolvePythonBin];
    NSString *wb = [self resolveWorkbenchScript];
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
        NSTask *t = [[NSTask alloc] init];
        t.executableURL = [NSURL fileURLWithPath:py];
        t.arguments = @[wb, @"voice-daemon", @"start"];
        t.standardOutput = [NSFileHandle fileHandleWithNullDevice];
        t.standardError = [NSFileHandle fileHandleWithNullDevice];
        @try { [t launchAndReturnError:nil]; [t waitUntilExit]; } @catch (NSException *e) { (void)e; }
        self.lastVoiceStatusCheck = 0;
        dispatch_async(dispatch_get_main_queue(), ^{ [self refreshVoiceDaemonBadgeIfNeeded]; });
    });
}

- (double)fileMtimeSec:(NSString *)path minSize:(off_t)minSize {
    if (!path || path.length == 0) return 0.0;
    struct stat st;
    if (stat(path.UTF8String, &st) != 0) return 0.0;
    if (st.st_size < minSize) return 0.0;
    return (double)st.st_mtimespec.tv_sec + (double)st.st_mtimespec.tv_nsec / 1e9;
}

- (NSString *)freshVoiceClipPathForNow:(NSTimeInterval)nowSec {
    NSArray<NSString *> *cands = self.latestClipPath.length > 0
        ? @[self.latestClipPath, self.defaultClipPath ?: @""]
        : @[self.defaultClipPath ?: @""];
    for (NSString *p in cands) {
        double mt = [self fileMtimeSec:p minSize:8000];
        if (mt > 0.0 && fabs(nowSec - mt) < 10.0) {
            // Snapshot to an isolated per-turn WAV so subsequent office ambient noise NEVER clobbers the live shared clip mid-ASR!
            NSString *snap = [NSString stringWithFormat:@"/tmp/omni-turn-clip-%d.wav", (int)getuid()];
            NSFileManager *fm = [NSFileManager defaultManager];
            [fm removeItemAtPath:snap error:nil];
            if ([fm copyItemAtPath:p toPath:snap error:nil]) {
                chmod(snap.UTF8String, 0600);
                return snap;
            }
            return p;
        }
    }
    return nil;
}

- (void)refreshVoiceprintStatus {
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
        NSDictionary *resp = [self sendDaemonRPC:@{@"op": @"voiceprint-status"} timeoutSec:5];
        if (!resp && [self ensureDaemonRunning]) {
            resp = [self sendDaemonRPC:@{@"op": @"voiceprint-status"} timeoutSec:5];
        }
        if (!resp) return;
        dispatch_async(dispatch_get_main_queue(), ^{
            self.vpEnrolled = [resp[@"enrolled"] boolValue];
            self.vpEnabled = [resp[@"enabled"] boolValue];
            if ([resp[@"mode"] isKindOfClass:[NSString class]] && [resp[@"mode"] length] > 0) {
                self.vpMode = resp[@"mode"];
            }
            [self emitJSCall:@"onVoiceprintStatus" dict:@{
                @"enrolled": @(self.vpEnrolled),
                @"enabled": @(self.vpEnabled),
                @"mode": self.vpMode ?: @"standard",
                @"threshold": resp[@"threshold"] ?: @(0.56),
                @"model_ready": resp[@"model_ready"] ?: @NO
            }];
        });
    });
}

- (void)setVoiceprintConfigEnabled:(NSNumber *)enabledObj mode:(NSString *)modeStr {
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSMutableDictionary *req = [NSMutableDictionary dictionaryWithObject:@"voiceprint-config" forKey:@"op"];
        if (enabledObj != nil) req[@"enabled"] = enabledObj;
        if (modeStr.length > 0) req[@"mode"] = modeStr;
        NSDictionary *resp = [self sendDaemonRPC:req timeoutSec:6];
        if (!resp && [self ensureDaemonRunning]) {
            resp = [self sendDaemonRPC:req timeoutSec:6];
        }
        dispatch_async(dispatch_get_main_queue(), ^{
            if (!resp || ![resp[@"ok"] boolValue]) {
                [self emitJSCall:@"onState" dict:@{
                    @"state": @"speaking",
                    @"kicker": @"TIANSHU · VOICEPRINT",
                    @"text": @"尚未录入主人声纹，请先点击「录入主人声纹」说 5 句话。",
                    @"sub": @"端侧 CAM++ 仅存 192 维数学向量，不保留录音"
                }];
                [self.collapseTimer invalidate];
                self.collapseTimer = [NSTimer scheduledTimerWithTimeInterval:3.2 repeats:NO block:^(NSTimer * _Nonnull t) {
                    (void)t;
                    [self emitJSCall:@"onState" dict:@{@"state": @"idle"}];
                }];
                return;
            }
            self.vpEnrolled = [resp[@"enrolled"] boolValue];
            self.vpEnabled = [resp[@"enabled"] boolValue];
            self.vpMode = [resp[@"mode"] isKindOfClass:[NSString class]] ? resp[@"mode"] : @"standard";
            [self emitJSCall:@"onVoiceprintStatus" dict:@{
                @"enrolled": @(self.vpEnrolled),
                @"enabled": @(self.vpEnabled),
                @"mode": self.vpMode
            }];
            NSString *summary = [NSString stringWithFormat:@"声纹认主已%@ · 当前模式：%@ (阈值 %.2f)",
                self.vpEnabled ? @"开启" : @"关闭",
                self.vpMode,
                [resp[@"threshold"] doubleValue]];
            if (!self.panel.isVisible) [self.panel orderFrontRegardless];
            [self emitJSCall:@"onState" dict:@{
                @"state": @"speaking",
                @"kicker": @"TIANSHU · VOICEPRINT",
                @"text": summary,
                @"sub": @"按住右 Option 可随时启动工位对讲"
            }];
            [self.collapseTimer invalidate];
            self.collapseTimer = [NSTimer scheduledTimerWithTimeInterval:2.6 repeats:NO block:^(NSTimer * _Nonnull t) {
                (void)t;
                [self emitJSCall:@"onState" dict:@{@"state": @"idle"}];
            }];
        });
    });
}

- (void)clearVoiceprintProfile {
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSDictionary *resp = [self sendDaemonRPC:@{@"op": @"voiceprint-clear"} timeoutSec:6];
        if (!resp && [self ensureDaemonRunning]) {
            resp = [self sendDaemonRPC:@{@"op": @"voiceprint-clear"} timeoutSec:6];
        }
        dispatch_async(dispatch_get_main_queue(), ^{
            self.vpEnrolled = NO;
            self.vpEnabled = NO;
            [self emitJSCall:@"onVoiceprintStatus" dict:@{@"enrolled": @NO, @"enabled": @NO, @"mode": @"standard"}];
            if (!self.panel.isVisible) [self.panel orderFrontRegardless];
            [self emitJSCall:@"onState" dict:@{
                @"state": @"speaking",
                @"kicker": @"TIANSHU · VOICEPRINT",
                @"text": @"已清除本地声纹向量，已恢复开放语音唤醒。",
                @"sub": @"随时可通过菜单栏 ✦ 重新录入"
            }];
            [self.collapseTimer invalidate];
            self.collapseTimer = [NSTimer scheduledTimerWithTimeInterval:2.6 repeats:NO block:^(NSTimer * _Nonnull t) {
                (void)t;
                [self emitJSCall:@"onState" dict:@{@"state": @"idle"}];
            }];
        });
    });
}

- (void)cleanupEnrollmentTempWavs {
    NSFileManager *fm = [NSFileManager defaultManager];
    for (NSString *p in self.enrollWavs) {
        if ([p hasPrefix:@"/tmp/omni_enroll_"]) {
            [fm removeItemAtPath:p error:nil];
        }
    }
    [self.enrollWavs removeAllObjects];
}

- (NSString *)normalizeEnrollText:(NSString *)raw {
    if (!raw || raw.length == 0) return @"";
    NSString *s = [[raw lowercaseString] copy];
    NSArray<NSString *> *tianshuHomophones = @[
        @"天枢星", @"天数", @"天书", @"天舒", @"天树", @"天叔", @"天输", @"天属", @"天术",
        @"添书", @"甜书", @"天苏", @"天鼠", @"天署", @"天姝", @"天淑", @"天蔬", @"天梳",
        @"听书", @"填书", @"田叔", @"田书", @"tianshu"
    ];
    for (NSString *h in tianshuHomophones) {
        s = [s stringByReplacingOccurrencesOfString:h withString:@"天枢"];
    }
    NSArray<NSString *> *homophones = @[
        @"家维斯", @"加维斯", @"假维斯", @"甲维斯", @"佳维斯", @"嘉维斯", @"价维斯", @"驾维斯",
        @"贾威斯", @"家威斯", @"加威斯", @"贾微丝", @"加微丝", @"家微丝", @"假微丝", @"甲微丝",
        @"贾维思", @"贾维司", @"家维思", @"加维思", @"贾伟斯", @"夹维斯", @"jarvis"
    ];
    for (NSString *h in homophones) {
        s = [s stringByReplacingOccurrencesOfString:h withString:@"贾维斯"];
    }
    NSCharacterSet *strip = [NSCharacterSet characterSetWithCharactersInString:@" \t\n\r，,。、.！!？?:：;；\"'“”‘’「」『』()（）-—"];
    NSArray<NSString *> *parts = [s componentsSeparatedByCharactersInSet:strip];
    return [parts componentsJoinedByString:@""];
}

// Returns: 1 = MATCHED, 0 = STILL_PARTIAL_WAIT, -1 = MISMATCH_OR_INCOMPLETE
- (NSInteger)evaluateEnrollPhrase:(NSString *)heard expected:(NSString *)expected isFinal:(BOOL)isFinal silenceSec:(double)silenceSec outReason:(NSString **)outReason {
    NSString *h = [self normalizeEnrollText:heard];
    NSString *e = [self normalizeEnrollText:expected];
    if (h.length == 0 || e.length == 0) {
        if (outReason) *outReason = @"未听到清晰语音";
        return isFinal ? -1 : 0;
    }

    // Prompt #0 ("你好天枢" or legacy "天枢"/"贾维斯") — concise wake word check
    if (e.length <= 5) {
        BOOL hasWake = ([h containsString:@"天枢"] || [h containsString:@"贾维斯"] || [h containsString:@"维斯"] || [h containsString:@"小贾"]);
        if (hasWake && h.length <= 10) {
            return 1;
        }
        if (isFinal || silenceSec >= 1.55) {
            if (outReason) *outReason = [NSString stringWithFormat:@"⚠️ 刚才听到“%@”，与「%@」不符，请重说一遍", heard, expected];
            return -1;
        }
        return 0;
    }

    // Prompts #1-#4 — compute normalized character coverage & completion ratio
    NSUInteger hits = 0;
    for (NSUInteger i = 0; i < e.length; i++) {
        NSString *ch = [e substringWithRange:NSMakeRange(i, 1)];
        if ([h containsString:ch]) hits++;
    }
    double coverage = (double)hits / (double)e.length;
    double lenRatio = (double)h.length / (double)e.length;

    // Require BOTH sufficient phrase match (>= 0.62) AND sufficient completion length (>= 0.65)
    // so saying only "贾维斯" when expecting "贾维斯，打开微信" NEVER jumps prematurely!
    if (coverage >= 0.62 && lenRatio >= 0.65) {
        return 1;
    }

    // If user already started speaking matching prefix and hasn't finished yet, WAIT patiently up to 1.90s!
    BOOL looksLikePrefix = ([h containsString:@"天枢"] || [h containsString:@"贾维斯"] || hits >= 2);
    if (!isFinal && looksLikePrefix && lenRatio < 0.65 && silenceSec < 1.90) {
        return 0;
    }
    if (!isFinal && silenceSec < 1.65) {
        return 0;
    }

    if (outReason) {
        if (looksLikePrefix && lenRatio < 0.65) {
            *outReason = [NSString stringWithFormat:@"⚠️ 刚才只听到“%@”未说完，请完整重说「%@」", heard, expected];
        } else {
            *outReason = [NSString stringWithFormat:@"⚠️ 刚才听到“%@”与提示句不符，请照提示重说一遍", heard];
        }
    }
    return -1;
}

- (void)handleEnrollEvaluationForText:(NSString *)heard isFinal:(BOOL)isFinal silenceSec:(double)silenceSec srcClip:(NSString *)srcClip nowSec:(NSTimeInterval)nowSec {
    if (!self.enrolling || self.enrollStep < 0 || self.enrollStep >= (NSInteger)self.enrollPrompts.count) return;
    NSString *expected = self.enrollPrompts[self.enrollStep];
    NSString *reason = nil;
    NSInteger verdict = [self evaluateEnrollPhrase:heard expected:expected isFinal:isFinal silenceSec:silenceSec outReason:&reason];

    if (verdict == 0) {
        // Still speaking / mid-sentence pause: keep waiting patiently!
        return;
    }

    double cmt = [self fileMtimeSec:srcClip minSize:100];
    if (verdict < 0) {
        // Mismatch or incomplete utterance: DO NOT advance! Discard clip and notify user to repeat!
        if (cmt > self.enrollClipMtime) self.enrollClipMtime = cmt;
        self.enrollLastCommittedText = heard;
        self.enrollLastStepTs = nowSec;
        self.enrollLastText = @"";
        self.enrollTextChangeTs = 0.0;
        [self emitJSCall:@"onEnrollProgress" dict:@{
            @"active": @YES,
            @"step": @(self.enrollStep),
            @"total": @(self.enrollPrompts.count),
            @"prompt": expected,
            @"retry": @YES,
            @"feedback": reason ?: @"⚠️ 与提示句不符，请照提示重说一遍"
        }];
        return;
    }

    // verdict == 1 (MATCHED!): verify fresh WAV clip (>= 6.4 KB ~ 0.20s) before advancing!
    double validCmt = [self fileMtimeSec:srcClip minSize:6400];
    if (validCmt <= self.enrollClipMtime + 0.05) {
        if (isFinal || silenceSec >= 1.8) {
            self.enrollLastCommittedText = heard;
            self.enrollLastStepTs = nowSec;
            self.enrollLastText = @"";
            self.enrollTextChangeTs = 0.0;
            [self emitJSCall:@"onEnrollProgress" dict:@{
                @"active": @YES,
                @"step": @(self.enrollStep),
                @"total": @(self.enrollPrompts.count),
                @"prompt": expected,
                @"retry": @YES,
                @"feedback": @"⚠️ 声音太短或未采到音频，请靠近麦克风正常重说一遍"
            }];
        }
        return;
    }

    NSString *dst = [NSString stringWithFormat:@"/tmp/omni_enroll_%d_%ld.wav", (int)getuid(), (long)self.enrollStep];
    [[NSFileManager defaultManager] removeItemAtPath:dst error:nil];
    if ([[NSFileManager defaultManager] copyItemAtPath:srcClip toPath:dst error:nil]) {
        chmod(dst.UTF8String, 0600);
        [self.enrollWavs addObject:dst];
        self.enrollStep += 1;
        self.enrollClipMtime = validCmt;
        self.enrollLastCommittedText = heard;
        self.enrollLastStepTs = nowSec;
        self.enrollLastText = @"";
        self.enrollTextChangeTs = 0.0;
        if (self.enrollStep < (NSInteger)self.enrollPrompts.count) {
            [self emitJSCall:@"onEnrollProgress" dict:@{
                @"active": @YES,
                @"step": @(self.enrollStep),
                @"total": @(self.enrollPrompts.count),
                @"prompt": self.enrollPrompts[self.enrollStep],
                @"chime": @YES,
                @"feedback": [NSString stringWithFormat:@"✅ 第 %ld 句已收录，请继续说下一句", (long)self.enrollStep]
            }];
        } else {
            [self finishVoiceprintEnrollment];
        }
    }
}

- (void)startVoiceprintEnrollment {
    if (!self.voiceRunningCached) {
        [self toggleVoiceDaemon:YES];
    }
    [self cleanupEnrollmentTempWavs];
    // Short, crisp 1-line Chinese prompts (<= 10 chars each, zero wrapping/clipping, rich phoneme diversity!)
    self.enrollPrompts = @[
        @"你好天枢",
        @"天枢，开始认主",
        @"天枢，打开微信",
        @"天枢，查一下知识库",
        @"天枢，帮我看下屏幕"
    ];
    self.enrollWavs = [NSMutableArray array];
    self.enrolling = YES;
    NSString *enrLock = [NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot/vp_enrolling.lock"];
    [[NSFileManager defaultManager] createDirectoryAtPath:[enrLock stringByDeletingLastPathComponent] withIntermediateDirectories:YES attributes:nil error:nil];
    [@"1\n" writeToFile:enrLock atomically:YES encoding:NSUTF8StringEncoding error:nil];
    self.enrollStep = 0;
    self.enrollLastText = @"";
    self.enrollLastCommittedText = @"";
    self.enrollTextChangeTs = 0.0;
    self.enrollLastStepTs = 0.0;
    self.enrollClipMtime = [self fileMtimeSec:self.defaultClipPath minSize:100];
    self.wakeLatched = NO;
    self.bareWakeAcked = NO;
    self.followUpUntil = 0.0;
    self.pendingCmdText = @"";
    self.pendingCmdDispatched = NO;

    [self.collapseTimer invalidate];
    self.collapseTimer = nil;
    // ALWAYS expand lens & bring floating HUD to front (even when OmniPilot Main Console is open!)
    [self applyExpanded:YES focusInput:NO];
    [self.panel orderFrontRegardless];
    [self emitJSCall:@"onEnrollProgress" dict:@{
        @"active": @YES,
        @"step": @0,
        @"total": @(self.enrollPrompts.count),
        @"prompt": self.enrollPrompts[0],
        @"chime": @YES
    }];
}

- (void)redoPreviousEnrollStep {
    if (!self.enrolling || self.enrollStep <= 0) return;
    self.enrollStep -= 1;
    if (self.enrollWavs.count > 0) {
        NSString *lastW = [self.enrollWavs lastObject];
        if ([lastW hasPrefix:@"/tmp/omni_enroll_"]) {
            [[NSFileManager defaultManager] removeItemAtPath:lastW error:nil];
        }
        [self.enrollWavs removeLastObject];
    }
    self.enrollLastText = @"";
    self.enrollLastCommittedText = @"";
    self.enrollTextChangeTs = 0.0;
    self.enrollLastStepTs = [[NSDate date] timeIntervalSince1970];
    self.enrollClipMtime = [self fileMtimeSec:self.defaultClipPath minSize:100];
    [self emitJSCall:@"onEnrollProgress" dict:@{
        @"active": @YES,
        @"step": @(self.enrollStep),
        @"total": @(self.enrollPrompts.count),
        @"prompt": self.enrollPrompts[self.enrollStep],
        @"feedback": [NSString stringWithFormat:@"已退回第 %ld 句，请重新说出提示句", (long)(self.enrollStep + 1)]
    }];
}

- (void)cancelVoiceprintEnrollment {
    self.enrolling = NO;
    [[NSFileManager defaultManager] removeItemAtPath:[NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot/vp_enrolling.lock"] error:nil];
    [self cleanupEnrollmentTempWavs];
    [self emitJSCall:@"onEnrollProgress" dict:@{@"active": @NO}];
}

- (void)finishVoiceprintEnrollment {
    self.enrolling = NO;
    [[NSFileManager defaultManager] removeItemAtPath:[NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot/vp_enrolling.lock"] error:nil];
    NSArray<NSString *> *wavs = [self.enrollWavs copy];
    NSString *mode = (self.vpMode.length > 0) ? self.vpMode : @"standard";
    [self emitJSCall:@"onState" dict:@{
        @"state": @"working",
        @"kicker": @"TIANSHU · VOICEPRINT",
        @"text": @"正在提取 192 维端侧声纹向量 (3D-Speaker CAM++)…",
        @"sub": @"纯本地 ONNX 运算 · 完成后立刻销毁临时音频"
    }];
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSDictionary *req = @{
            @"op": @"voiceprint-enroll",
            @"wav_paths": wavs ?: @[],
            @"mode": mode,
            @"cleanup_wavs": @YES
        };
        NSDictionary *resp = [self sendDaemonRPC:req timeoutSec:35];
        if (!resp && [self ensureDaemonRunning]) {
            resp = [self sendDaemonRPC:req timeoutSec:35];
        }
        dispatch_async(dispatch_get_main_queue(), ^{
            [self.enrollWavs removeAllObjects];
            if (resp && [resp[@"ok"] boolValue]) {
                self.vpEnrolled = YES;
                self.vpEnabled = YES;
                double sc = [resp[@"consistency"] doubleValue];
                double th = [resp[@"threshold"] doubleValue];
                [self emitJSCall:@"onVoiceprintStatus" dict:@{
                    @"enrolled": @YES,
                    @"enabled": @YES,
                    @"mode": resp[@"mode"] ?: mode
                }];
                [self emitJSCall:@"onEnrollProgress" dict:@{
                    @"active": @NO,
                    @"done_text": @"主人声纹录入完成，现在办公室只听你的！",
                    @"done_sub": [NSString stringWithFormat:@"自一致性 %.2f · 判定阈值 %.2f · 按住右 Option 随时工位对讲", sc, th]
                }];
                [self.collapseTimer invalidate];
                self.collapseTimer = [NSTimer scheduledTimerWithTimeInterval:4.5 repeats:NO block:^(NSTimer * _Nonnull t) {
                    (void)t;
                    [self emitJSCall:@"onState" dict:@{@"state": @"idle"}];
                }];
            } else {
                NSString *err = [resp[@"error"] isKindOfClass:[NSString class]] ? resp[@"error"] : @"enrollment_failed";
                [self emitJSCall:@"onEnrollProgress" dict:@{
                    @"active": @NO,
                    @"done_text": [NSString stringWithFormat:@"声纹录入未成功 (%@)，请靠近麦克风重试。", err],
                    @"done_sub": @"提示：确保已开启端侧语音并正常发声 1~2 秒"
                }];
                [self.collapseTimer invalidate];
                self.collapseTimer = [NSTimer scheduledTimerWithTimeInterval:4.2 repeats:NO block:^(NSTimer * _Nonnull t) {
                    (void)t;
                    [self emitJSCall:@"onState" dict:@{@"state": @"idle"}];
                }];
            }
        });
    });
}

- (void)dispatchJarvisTurn:(NSString *)utterance speak:(BOOL)speak {
    [self dispatchJarvisTurn:utterance speak:speak voiceClip:nil isPtt:NO];
}

- (void)dispatchJarvisTurn:(NSString *)utterance speak:(BOOL)speak voiceClip:(NSString *)voiceClip isPtt:(BOOL)isPtt {
    NSString *u = [utterance stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (u.length == 0) return;
    [self refreshFrontmostContextAppAndPush];
    NSString *ctxSnap = self.activeExternalApp ?: @"";
    NSUInteger generation = ++self.turnGeneration;
    self.isBusy = YES;
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        NSMutableDictionary *req = [NSMutableDictionary dictionaryWithDictionary:@{
            @"op": @"jarvis-turn",
            @"utterance": u,
            @"speak": @(speak),
            @"is_ptt": @(isPtt),
            @"context_app": ctxSnap
        }];
        if (voiceClip.length > 0) {
            req[@"voice_clip"] = voiceClip;
        }
        NSDictionary *resp = [self sendDaemonRPC:req timeoutSec:150];
        if (!resp && [self ensureDaemonRunning]) {
            resp = [self sendDaemonRPC:req timeoutSec:150];
        }
        dispatch_async(dispatch_get_main_queue(), ^{
            if (generation != self.turnGeneration) return;
            self.isBusy = NO;
            if (!resp) {
                [self emitJSCall:@"onState" dict:@{
                    @"state": @"speaking",
                    @"kicker": @"TIANSHU · OFFLINE",
                    @"text": @"热引擎拉起超时，请点菜单栏「打开 OmniPilot 主控制台」检查。",
                    @"sub": @"点击磁核收起",
                    @"route": @"ERROR"
                }];
                return;
            }
            NSString *routeStr = [resp[@"route"] isKindOfClass:[NSString class]] ? resp[@"route"] : @"";
            if ([routeStr isEqualToString:@"SPEAKER_REJECTED"]) {
                self.wakeLatched = NO;
                self.bareWakeAcked = NO;
                self.followUpUntil = 0.0;
                self.pendingCmdText = @"";
                self.pendingCmdDispatched = NO;
                double sc = [resp[@"speaker_score"] doubleValue];
                double th = [resp[@"speaker_threshold"] doubleValue];
                [self evalJS:@"window.__jarvis && window.__jarvis.onSpeakerBadge('block', '非主人拦截');"];
                [self emitJSCall:@"onState" dict:@{
                    @"state": @"speaking",
                    @"kicker": @"TIANSHU · VOICEPRINT GUARD",
                    @"text": [NSString stringWithFormat:@"🛡 已静默拦截非主人声音 (相似度 %.2f < %.2f)", sc, th],
                    @"sub": @"仅响应主人声纹 · 按住右 Option 可随时对讲",
                    @"route": @"BLOCKED"
                }];
                [self.collapseTimer invalidate];
                self.collapseTimer = [NSTimer scheduledTimerWithTimeInterval:2.2 repeats:NO block:^(NSTimer * _Nonnull t) {
                    (void)t;
                    [self emitJSCall:@"onState" dict:@{@"state": @"idle"}];
                    if (self.vpEnrolled && self.vpEnabled) {
                        [self evalJS:@"window.__jarvis && window.__jarvis.onSpeakerBadge('ok', '声纹认主');"];
                    }
                }];
                return;
            }
            if ([resp[@"speaker_enrolled"] boolValue] && [resp[@"speaker_verified"] boolValue] && !isPtt) {
                double sc = [resp[@"speaker_score"] doubleValue];
                if (sc > 0.0 && sc < 0.999) {
                    NSString *badgeJs = [NSString stringWithFormat:@"window.__jarvis && window.__jarvis.onSpeakerBadge('ok', '主人 %.2f');", sc];
                    [self evalJS:badgeJs];
                }
            }
            if ([resp[@"keep_listening"] boolValue]) {
                self.followUpUntil = [[NSDate date] timeIntervalSince1970] + 22.0;
            }
            BOOL uncertain = [routeStr isEqualToString:@"REVIEW"];
            if ((!speak || uncertain) && [resp[@"reply"] isKindOfClass:[NSString class]]) {
                [self emitJSCall:@"onState" dict:@{
                    @"state": @"speaking",
                    @"kicker": [NSString stringWithFormat:@"TIANSHU · %@", resp[@"route"] ?: @"REPLY"],
                    @"text": resp[@"reply"],
                    @"sub": uncertain ? @"未自动重试 · 请核对聊天窗口" : @"静音模式 · 5 秒后自动待机",
                    @"route": resp[@"route"] ?: @"CHAT"
                }];
                [self.collapseTimer invalidate];
                self.collapseTimer = [NSTimer scheduledTimerWithTimeInterval:5.2 repeats:NO block:^(NSTimer * _Nonnull t) {
                    (void)t;
                    [self emitJSCall:@"onState" dict:@{@"state": @"idle"}];
                }];
            }
        });
    });
}

- (void)dispatchBargeInStop {
    ++self.turnGeneration;
    self.isBusy = NO;
    self.wakeLatched = NO;
    self.bareWakeAcked = NO;
    self.followUpUntil = 0;
    self.pendingCmdText = @"";
    self.pendingCmdDispatched = NO;
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_USER_INITIATED, 0), ^{
        [self sendDaemonRPC:@{@"op": @"jarvis-stop"} timeoutSec:4];
    });
}

- (void)commitVoiceCommand:(NSString *)cmdText nowSec:(NSTimeInterval)nowSec {
    [self commitVoiceCommand:cmdText nowSec:nowSec isPtt:NO];
}

- (void)commitVoiceCommand:(NSString *)cmdText nowSec:(NSTimeInterval)nowSec isPtt:(BOOL)isPtt {
    NSString *clean = [cmdText stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (clean.length < 2) return;
    // Deduplicate against delayed is_final from OmniPilotVoice (up to 26s for same sentence)
    if ([clean isEqualToString:(self.lastDispatchedCmd ?: @"")] && (nowSec - self.lastDispatchedTs) < 26.0) {
        return;
    }
    self.lastDispatchedCmd = clean;
    self.lastDispatchedTs = nowSec;
    self.pendingCmdText = clean;
    self.pendingCmdDispatched = YES;
    self.wakeLatched = NO;
    self.bareWakeAcked = NO;
    self.followUpUntil = 0;

    NSString *clip = [self freshVoiceClipPathForNow:nowSec];
    [self emitJSCall:@"onState" dict:@{
        @"state": @"working",
        @"kicker": isPtt ? @"TIANSHU · PTT EXECUTING" : @"TIANSHU · EXECUTING",
        @"text": [NSString stringWithFormat:@"收到，正在处理：「%@」", clean],
        @"sub": isPtt ? @"工位对讲机指令 · 正在执行" : @"正在声纹核验与执行 · 单击磁核或喊「停」可急停",
        @"route": isPtt ? @"PTT" : @"VOICE"
    }];
    [self dispatchJarvisTurn:clean speak:self.ttsEnabled voiceClip:clip isPtt:isPtt];
}

#pragma mark - Bulletproof 50ms Two-Step Voice Wake & Smart Anti-Echo

- (BOOL)isAbortUtterance:(NSString *)txt {
    NSString *low = [[txt stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]] lowercaseString];
    if (low.length == 0 || low.length > 16) return NO;
    NSArray<NSString *> *stops = @[@"停止", @"停下", @"停一下", @"别动", @"别说了", @"闭嘴", @"安静", @"取消", @"算了", @"急停", @"stop", @"abort", @"quiet"];
    for (NSString *s in stops) {
        if ([low isEqualToString:s] || [low hasPrefix:s]) return YES;
    }
    return NO;
}

- (BOOL)extractJarvisWake:(NSString *)txt outTail:(NSString **)outTail {
    NSString *cleaned = [txt stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (cleaned.length < 2) {
        if (outTail) *outTail = @"";
        return NO;
    }
    NSString *low = [cleaned lowercaseString];
    NSArray<NSString *> *wakes = @[
        @"你好天枢", @"嗨天枢", @"嘿天枢", @"hey tianshu", @"hi tianshu", @"tianshu",
        @"天枢星", @"天枢",
        @"你好天数", @"你好天书", @"嗨天书", @"嘿天书", @"你好天舒",
        @"天数", @"天书", @"天舒", @"天树", @"天叔", @"天输", @"天属", @"天术",
        @"添书", @"甜书", @"天苏", @"天鼠", @"天署", @"天姝", @"天淑", @"听书", @"填书", @"田叔", @"田书",
        @"你好贾维斯", @"嗨贾维斯", @"嘿贾维斯", @"hey jarvis", @"hi jarvis", @"jarvis",
        @"贾维斯", @"家维斯", @"加维斯", @"假维斯", @"甲维斯", @"佳维斯", @"嘉维斯", @"价维斯", @"驾维斯",
        @"贾威斯", @"家威斯", @"加威斯", @"贾微丝", @"加微丝", @"家微丝", @"假微丝", @"甲微丝",
        @"贾维思", @"贾维司", @"家维思", @"加维思", @"贾伟斯", @"夹维斯", @"小贾", @"维斯"
    ];
    NSString *bestW = nil;
    NSRange bestR = NSMakeRange(NSNotFound, 0);
    for (NSString *w in wakes) {
        NSRange r = [low rangeOfString:w];
        if (r.location != NSNotFound && r.location <= 4) {
            if (bestR.location == NSNotFound || r.location < bestR.location ||
                (r.location == bestR.location && r.length > bestR.length)) {
                bestR = r;
                bestW = w;
            }
        }
    }
    if (!bestW) {
        if (outTail) *outTail = cleaned;
        return NO;
    }
    NSUInteger after = bestR.location + bestR.length;
    NSString *tail = (after < cleaned.length) ? [cleaned substringFromIndex:after] : @"";
    NSCharacterSet *trim = [NSCharacterSet characterSetWithCharactersInString:@" ，,。:：!！?？\t\n"];
    tail = [tail stringByTrimmingCharactersInSet:trim];
    if (outTail) *outTail = tail;
    return YES;
}

- (BOOL)isLikelyEchoOfJarvis:(NSString *)txt {
    if (![[NSFileManager defaultManager] fileExistsAtPath:self.speakingLockPath]) return NO;
    NSString *cleaned = [txt stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
    if (cleaned.length == 0) return YES;

    // Read Jarvis's currently playing utterance from jarvis_speaking.lock JSON
    NSString *spoken = @"";
    NSData *d = [NSData dataWithContentsOfFile:self.speakingLockPath];
    if (d) {
        id obj = [NSJSONSerialization JSONObjectWithData:d options:0 error:nil];
        if ([obj isKindOfClass:[NSDictionary class]] && [obj[@"text"] isKindOfClass:[NSString class]]) {
            spoken = obj[@"text"];
        }
    }
    // Suppress self-echo of Jarvis's own short acks ("我在", "请讲", "收到"),
    // while allowing genuine multi-word user commands ("打开微信给张三发一句下午好") to barge in!
    NSArray<NSString *> *ackWords = @[@"我在", @"请讲", @"收到", @"马上处理", @"我看一眼", @"已停止", @"好的"];
    for (NSString *aw in ackWords) {
        if ([cleaned isEqualToString:aw] || (cleaned.length <= 7 && [cleaned containsString:aw])) {
            return YES;
        }
    }
    if (spoken.length > 0 && cleaned.length >= 2 && [spoken containsString:cleaned]) {
        return YES;
    }
    return NO;
}

- (NSString *)normalizeLiveTianshuTranscript:(NSString *)raw {
    if (!raw || raw.length < 2) return raw ?: @"";
    static NSRegularExpression *leadRe = nil;
    static NSRegularExpression *midRe = nil;
    static dispatch_once_t onceToken;
    dispatch_once(&onceToken, ^{
        leadRe = [NSRegularExpression regularExpressionWithPattern:@"^((?:(?:你好|嗨|嘿|呼叫|喂)[，,、\\s]*)?)(?:天\\s*枢\\s*星|天\\s*书|天\\s*舒|天\\s*殊|添\\s*书|甜\\s*书|天\\s*苏|天\\s*鼠|天\\s*署|天\\s*姝|天\\s*淑|天\\s*蔬|天\\s*梳|天\\s*树|天\\s*叔|天\\s*输|天\\s*属|天\\s*术|田\\s*叔|田\\s*书|填\\s*书|天\\s*数(?!(?:不够|太多|太少|太长|统计|计算|上限|限制))|听\\s*书(?!(?:软件|模式|功能|平台|app)))(?!一样)" options:NSRegularExpressionCaseInsensitive error:nil];
        midRe = [NSRegularExpression regularExpressionWithPattern:@"(?<![看像本部字])(?<!简直是)(?<!真是)(?<!都是)(?:天\\s*书|天\\s*舒|天\\s*殊|添\\s*书|甜\\s*书|天\\s*苏|天\\s*鼠|天\\s*署|天\\s*姝|天\\s*淑|天\\s*蔬|天\\s*梳|天\\s*叔|填\\s*书|田\\s*书)(?!一样)" options:0 error:nil];
    });
    NSString *s = raw;
    if (leadRe) {
        s = [leadRe stringByReplacingMatchesInString:s options:0 range:NSMakeRange(0, s.length) withTemplate:@"$1天枢"];
    }
    if (midRe) {
        s = [midRe stringByReplacingMatchesInString:s options:0 range:NSMakeRange(0, s.length) withTemplate:@"天枢"];
    }
    // Instant live HUD repair for Apple Speech ".007" ("零零七" misheard from "幺零七"/"一零七" -> ".107")
    static NSRegularExpression *ipZeroRe = nil;
    static dispatch_once_t ipOnce;
    dispatch_once(&ipOnce, ^{
        ipZeroRe = [NSRegularExpression regularExpressionWithPattern:@"(?<![0-9.])(\\d{1,3})\\.00(\\d)(?![0-9.])" options:0 error:nil];
    });
    if (ipZeroRe) {
        s = [ipZeroRe stringByReplacingMatchesInString:s options:0 range:NSMakeRange(0, s.length) withTemplate:@"$1.10$2"];
    }
    return s;
}

- (void)refreshVoiceDaemonBadgeIfNeeded {
    NSTimeInterval now = [[NSDate date] timeIntervalSince1970];
    if (now - self.lastVoiceStatusCheck < 3.0) return;
    self.lastVoiceStatusCheck = now;

    BOOL running = NO;
    NSString *vPidPath = [NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot/voice_daemon.pid"];
    NSString *pidStr = [NSString stringWithContentsOfFile:vPidPath encoding:NSUTF8StringEncoding error:nil];
    if (pidStr.length > 0) {
        pid_t p = (pid_t)[pidStr intValue];
        if (p > 1 && kill(p, 0) == 0) running = YES;
    }
    if (!running && self.voiceDesired && (now - self.lastVoiceAutoReviveTs) >= 15.0) {
        self.lastVoiceAutoReviveTs = now;
        [self ensureVoiceDaemonIfInstalled];
    }
    self.voiceRunningCached = running;
    [self evalJS:[NSString stringWithFormat:@"window.__jarvis && window.__jarvis.setVoiceStatus(%@);", running ? @"true" : @"false"]];
    [self refreshFrontmostContextAppAndPush];
}

- (void)pollFiles:(NSTimer *)timer {
    (void)timer;
    self.activeGuiRunCached = self.isBusy || (self.activeRunLockPath.length > 0 && [[NSFileManager defaultManager] fileExistsAtPath:self.activeRunLockPath]);
    [self updateMousePassthrough];
    [self refreshVoiceDaemonBadgeIfNeeded];
    NSTimeInterval nowSec = [[NSDate date] timeIntervalSince1970];

    // -1. Check external HUD command trigger from Main Console (e.g. start_enroll / refresh_vp)
    if (self.cmdFilePath.length > 0 && [[NSFileManager defaultManager] fileExistsAtPath:self.cmdFilePath]) {
        NSData *cmdData = [NSData dataWithContentsOfFile:self.cmdFilePath];
        [[NSFileManager defaultManager] removeItemAtPath:self.cmdFilePath error:nil];
        if (cmdData) {
            NSDictionary *cmd = [NSJSONSerialization JSONObjectWithData:cmdData options:0 error:nil];
            if ([cmd isKindOfClass:[NSDictionary class]]) {
                NSString *act = [cmd[@"action"] isKindOfClass:[NSString class]] ? cmd[@"action"] : @"";
                if ([act isEqualToString:@"start_enroll"]) {
                    [self startVoiceprintEnrollment];
                } else if ([act isEqualToString:@"cancel_enroll"]) {
                    [self cancelVoiceprintEnrollment];
                    [self applyExpanded:NO focusInput:NO];
                } else if ([act isEqualToString:@"refresh_vp"]) {
                    [self refreshVoiceprintStatus];
                } else if ([act isEqualToString:@"probe_hit"]) {
                    CGFloat px = [cmd[@"x"] doubleValue];
                    CGFloat py = [cmd[@"y"] doubleValue];
                    BOOL hit = [self isScreenPointInteractive:NSMakePoint(px, py)];
                    NSRect f = self.panel.frame;
                    NSDictionary *rep = @{
                        @"x": @(px), @"y": @(py), @"interactive": @(hit),
                        @"ignores_now": @(self.panel.ignoresMouseEvents),
                        @"expanded": @(self.isExpanded),
                        @"frame": @{@"x": @(f.origin.x), @"y": @(f.origin.y), @"w": @(f.size.width), @"h": @(f.size.height)}
                    };
                    NSString *outP = [NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot/jarvis_hit_probe.json"];
                    NSData *rd = [NSJSONSerialization dataWithJSONObject:rep options:0 error:nil];
                    if (rd) [rd writeToFile:outP atomically:YES];
                } else if ([act isEqualToString:@"probe_tap"]) {
                    [self evalJS:@"window.__jarvis && window.__jarvis.onNativeCoreTap();"];
                } else if ([act isEqualToString:@"probe_outside_click"]) {
                    CGFloat px = [cmd[@"x"] doubleValue];
                    CGFloat py = [cmd[@"y"] doubleValue];
                    [self dismissPopoverIfOutsidePoint:NSMakePoint(px, py)];
                } else if ([act isEqualToString:@"probe_perf"]) {
                    NSRect f = self.panel.frame;
                    NSPoint oc = [self currentOrbCenterScreen];
                    NSString *outP = [NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot/jarvis_perf_probe.json"];
                    [self.webView evaluateJavaScript:@"window.__jarvis && window.__jarvis.getPerfMetrics ? JSON.stringify(window.__jarvis.getPerfMetrics()) : '{}'"
                                   completionHandler:^(id _Nullable jsRes, NSError * _Nullable err) {
                        (void)err;
                        NSDictionary *jsMetrics = @{};
                        if ([jsRes isKindOfClass:[NSString class]]) {
                            NSData *jd = [(NSString *)jsRes dataUsingEncoding:NSUTF8StringEncoding];
                            id parsed = jd ? [NSJSONSerialization JSONObjectWithData:jd options:0 error:nil] : nil;
                            if ([parsed isKindOfClass:[NSDictionary class]]) jsMetrics = parsed;
                        }
                        NSDictionary *rep = @{
                            @"pid": @((int)getpid()),
                            @"expanded": @(self.isExpanded),
                            @"collapsing": @(self.isCollapsing),
                            @"hovering_core": @(self.hoveringCore),
                            @"core_hit_radius": @(kCoreHitRadius),
                            @"core_interactive_radius": @(kCoreInteractiveRadius),
                            @"core_grace_radius": @(kCoreHoverGraceRadius),
                            @"native_drag_events": @(self.nativeDragEventsCount),
                            @"orb_center": @{@"x": @(oc.x), @"y": @(oc.y)},
                            @"frame": @{@"x": @(f.origin.x), @"y": @(f.origin.y), @"w": @(f.size.width), @"h": @(f.size.height)},
                            @"js_perf": jsMetrics,
                        };
                        NSData *rd = [NSJSONSerialization dataWithJSONObject:rep options:0 error:nil];
                        if (rd) [rd writeToFile:outP atomically:YES];
                    }];
                }
            }
        }
    }

    // 0. Zero-TCC Right-Option Push-to-Talk ("工位对讲机"): hold Right Option >= 220ms to talk softly in noisy offices
    BOOL rOptDown = CGEventSourceKeyState(kCGEventSourceStateHIDSystemState, (CGKeyCode)kVK_RightOption);
    BOOL otherMod = CGEventSourceKeyState(kCGEventSourceStateHIDSystemState, (CGKeyCode)kVK_Space) ||
                    CGEventSourceKeyState(kCGEventSourceStateHIDSystemState, (CGKeyCode)kVK_Command) ||
                    CGEventSourceKeyState(kCGEventSourceStateHIDSystemState, (CGKeyCode)kVK_Control);
    if (rOptDown && !otherMod && !self.enrolling) {
        self.pttReleasePending = NO;
        if (self.pttDownSince <= 0.0) {
            self.pttDownSince = nowSec;
        } else if (!self.pttActive && (nowSec - self.pttDownSince) >= 0.22) {
            self.pttActive = YES;
            self.wakeLatched = YES;
            self.bareWakeAcked = YES;
            self.pendingCmdText = @"";
            self.pendingCmdDispatched = NO;
            self.followUpUntil = nowSec + 25.0;
            NSString *pttDir = [self.pttLockPath stringByDeletingLastPathComponent];
            [[NSFileManager defaultManager] createDirectoryAtPath:pttDir withIntermediateDirectories:YES attributes:nil error:nil];
            [@"1\n" writeToFile:self.pttLockPath atomically:YES encoding:NSUTF8StringEncoding error:nil];
            [self ensureVoiceDaemonIfInstalled];
            if (!self.panel.isVisible) [self.panel orderFrontRegardless];
            [self evalJS:@"window.__jarvis && window.__jarvis.onPttState(true, '');"];
        }
    } else {
        self.pttDownSince = 0.0;
        if (self.pttActive) {
            if (!self.pttReleasePending) {
                // Keep 240ms trailing grace so final syllable is never clipped!
                self.pttReleasePending = YES;
                self.pttReleaseDeadline = nowSec + 0.24;
            } else if (nowSec >= self.pttReleaseDeadline) {
                self.pttActive = NO;
                self.pttReleasePending = NO;
                self.pttLastReleaseTs = nowSec;
                self.followUpUntil = nowSec + 5.0;
                [[NSFileManager defaultManager] removeItemAtPath:self.pttLockPath error:nil];
                [self evalJS:@"window.__jarvis && window.__jarvis.onPttState(false, '');"];
            }
        }
    }

    // 1. Poll atomic jarvis_state.json
    NSData *stData = [NSData dataWithContentsOfFile:self.statePath];
    if (stData) {
        NSDictionary *st = [NSJSONSerialization JSONObjectWithData:stData options:0 error:nil];
        if ([st isKindOfClass:[NSDictionary class]]) {
            long long seq = [st[@"seq"] longLongValue];
            if (seq > 0 && seq != self.lastStateSeq) {
                self.lastStateSeq = seq;
                NSString *stateStr = [st[@"state"] isKindOfClass:[NSString class]] ? st[@"state"] : @"idle";
                if ([stateStr isEqualToString:@"idle"]) {
                    [self.collapseTimer invalidate];
                    self.collapseTimer = [NSTimer scheduledTimerWithTimeInterval:1.8 repeats:NO block:^(NSTimer * _Nonnull t) {
                        (void)t;
                        [self emitJSCall:@"onState" dict:st];
                    }];
                } else {
                    [self.collapseTimer invalidate];
                    self.collapseTimer = nil;
                    // When post-speech cognitive follow-up transitions HUD into `listening` ("灵识追听"),
                    // refresh a 19s hands-free follow-up window right as TTS ends so the user can answer directly!
                    if ([stateStr isEqualToString:@"listening"] && !self.enrolling) {
                        self.followUpUntil = nowSec + 19.0;
                        self.bareWakeAcked = YES;
                    }
                    [self emitJSCall:@"onState" dict:st];
                }
            }
        }
    }

    // 2. Bare-wake silence auto-ack (0.65s stable bare "贾维斯" -> instant <25ms "我在，请讲。" after speaker verify)
    if (!self.enrolling && !self.pttActive && self.wakeLatched && !self.bareWakeAcked && !self.isBusy) {
        NSString *tail = nil;
        BOOL isW = [self extractJarvisWake:(self.lastWakePartialText ?: @"") outTail:&tail];
        if (isW && tail.length < 2 && (nowSec - self.lastWakePartialChangeTs) >= 0.65) {
            self.bareWakeAcked = YES;
            self.followUpUntil = nowSec + 22.0;
            NSString *clip = [self freshVoiceClipPathForNow:nowSec];
            [self dispatchJarvisTurn:@"天枢" speak:self.ttsEnabled voiceClip:clip isPtt:NO];
        }
    }

    // 2b. Text-Stability Endpointer (CRITICAL for noisy offices!):
    // Even if office noise keeps raw mic RMS above VAD threshold (preventing OmniPilotVoice from emitting
    // is_final for 22s!), once recognized command text stops changing for 1.15s, commit IMMEDIATELY!
    if (!self.enrolling && !self.pttActive && self.pendingCmdText.length >= 2 && !self.pendingCmdDispatched && !self.isBusy) {
        if ((nowSec - self.pendingCmdChangeTs) >= 1.15) {
            [self commitVoiceCommand:self.pendingCmdText nowSec:nowSec isPtt:NO];
        }
    }

    // 2c. Enrollment text-stability completion check (patient mid-sentence wait + strict phrase validation!)
    if (self.enrolling && self.enrollLastText.length > 0 && self.enrollTextChangeTs > 0.0 && (nowSec - self.enrollLastStepTs) >= 1.15) {
        double sil = nowSec - self.enrollTextChangeTs;
        if (sil >= 0.75) {
            NSString *srcClip = (self.latestClipPath.length > 0) ? self.latestClipPath : self.defaultClipPath;
            [self handleEnrollEvaluationForText:self.enrollLastText isFinal:NO silenceSec:sil srcClip:srcClip nowSec:nowSec];
        }
    }

    // 3. Poll OmniPilotVoice live audio RMS + transcripts (~/.cache/omni-ui-pilot/voice_live.json)
    NSData *vData = [NSData dataWithContentsOfFile:self.voiceLivePath];
    if (!vData) return;
    NSDictionary *v = [NSJSONSerialization JSONObjectWithData:vData options:0 error:nil];
    if (![v isKindOfClass:[NSDictionary class]]) return;

    long long vseq = [v[@"seq"] longLongValue];
    long long tsMs = [v[@"ts_ms"] longLongValue];
    long long nowMs = (long long)(nowSec * 1000.0);
    BOOL fresh = (tsMs > 0 && llabs(nowMs - tsMs) < 4000);
    if (!fresh || vseq == self.lastVoiceSeq) return;
    self.lastVoiceSeq = vseq;

    double rms = [v[@"rms"] doubleValue];
    NSString *rawTxt = [v[@"text"] isKindOfClass:[NSString class]] ? v[@"text"] : @"";
    NSString *txt = [self normalizeLiveTianshuTranscript:rawTxt];
    BOOL isFinal = [v[@"is_final"] boolValue];
    BOOL isPttMsg = [v[@"ptt"] boolValue] || self.pttActive || ((nowSec - self.pttLastReleaseTs) < 3.5);
    NSString *clipFromVoice = [v[@"clip_path"] isKindOfClass:[NSString class]] ? v[@"clip_path"] : @"";
    if (clipFromVoice.length > 0) {
        self.latestClipPath = clipFromVoice;
    }

    // 3a. Voiceprint 5-phrase enrollment capture branch
    if (self.enrolling) {
        if (rms > 0.010) {
            [self emitJSCall:@"onVoiceLive" dict:@{@"rms": @(rms), @"text": @"", @"listening_ui": @NO, @"follow_up": @NO}];
        }
        if ((nowSec - self.enrollLastStepTs) < 1.15) {
            return;
        }
        if (txt.length > 0) {
            if ([txt isEqualToString:(self.enrollLastCommittedText ?: @"")] && (nowSec - self.enrollLastStepTs) < 2.5) {
                return;
            }
            if (![txt isEqualToString:(self.enrollLastText ?: @"")]) {
                self.enrollLastText = txt;
                self.enrollTextChangeTs = nowSec;
            }
            NSInteger safeStep = MIN(self.enrollStep, (NSInteger)self.enrollPrompts.count - 1);
            [self emitJSCall:@"onEnrollProgress" dict:@{
                @"active": @YES,
                @"step": @(self.enrollStep),
                @"total": @(self.enrollPrompts.count),
                @"prompt": self.enrollPrompts[MAX(0, safeStep)],
                @"heard": txt,
                @"chime": @NO
            }];
            if (isFinal) {
                NSString *srcClip = (clipFromVoice.length > 0) ? clipFromVoice : self.defaultClipPath;
                [self handleEnrollEvaluationForText:txt isFinal:YES silenceSec:2.0 srcClip:srcClip nowSec:nowSec];
            }
        }
        return;
    }

    BOOL isEcho = [self isLikelyEchoOfJarvis:txt];

    NSString *wakeTail = nil;
    BOOL jarvisWake = [self extractJarvisWake:txt outTail:&wakeTail];
    NSString *activeRunLock = [NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot/omni_active_run.lock"];
    BOOL activeGuiRun = self.isBusy || [[NSFileManager defaultManager] fileExistsAtPath:activeRunLock];
    // Never pop up HUD on random office background speech ("一个任务中心") while a GUI run is actively executing!
    BOOL inFollowUp = (!activeGuiRun && (nowSec < self.followUpUntil)) || isPttMsg;

    // Live PTT feedback while Right Option is held
    if (self.pttActive && !isFinal) {
        if (txt.length > 0) {
            NSString *esc = [[txt stringByReplacingOccurrencesOfString:@"\\" withString:@"\\\\"]
                             stringByReplacingOccurrencesOfString:@"'" withString:@"\\'"];
            [self evalJS:[NSString stringWithFormat:@"window.__jarvis && window.__jarvis.onPttState(true, '%@');", esc]];
        }
        return;
    }

    // IMMEDIATE partial wake-latch!
    if (jarvisWake && !isEcho) {
        if (!self.wakeLatched) {
            self.wakeLatched = YES;
            self.bareWakeAcked = NO;
            self.pendingCmdText = @"";
            self.pendingCmdDispatched = NO;
        }
        self.followUpUntil = nowSec + 22.0;
        if (![txt isEqualToString:(self.lastWakePartialText ?: @"")]) {
            self.lastWakePartialText = txt;
            self.lastWakePartialChangeTs = nowSec;
        }
        inFollowUp = YES;
    }

    // Track partial command text stability whenever user is actively speaking a command!
    if (!isEcho && !isFinal && !isPttMsg && txt.length > 0 && (jarvisWake || inFollowUp)) {
        NSString *candidateCmd = (jarvisWake ? wakeTail : txt);
        candidateCmd = [candidateCmd stringByTrimmingCharactersInSet:[NSCharacterSet whitespaceAndNewlineCharacterSet]];
        if (candidateCmd.length >= 2) {
            // Keep followUpUntil extended while user is actively speaking (never expire mid-sentence!)
            self.followUpUntil = nowSec + 22.0;
            if (![candidateCmd isEqualToString:(self.pendingCmdText ?: @"")]) {
                self.pendingCmdText = candidateCmd;
                self.pendingCmdChangeTs = nowSec;
                self.pendingCmdDispatched = NO;
                // v3.4.0 Speculative Screen Pre-Warm: while user is still speaking a screen-QA phrase,
                // pre-capture 1 RAM frame asynchronously so final SCREEN_QA hits cache in <0.1ms!
                if ((nowSec - self.lastPrewarmTs) >= 5.0) {
                    NSArray<NSString *> *visCues = @[@"看屏", @"屏幕", @"报错", @"画面", @"当前页面", @"帮我看", @"看看我", @"诊断"];
                    for (NSString *vc in visCues) {
                        if ([candidateCmd containsString:vc]) {
                            self.lastPrewarmTs = nowSec;
                            dispatch_async(dispatch_get_global_queue(QOS_CLASS_UTILITY, 0), ^{
                                [self sendDaemonRPC:@{@"op": @"prewarm-screen"} timeoutSec:3];
                            });
                            break;
                        }
                    }
                }
            }
        }
    }

    // Live RMS & transcript visual feedback on the 3D sculptural core (suppressed during active GUI run unless explicit wake/PTT)
    if (!isEcho && !activeGuiRun && (rms > 0.015 || jarvisWake || inFollowUp)) {
        if ((jarvisWake || inFollowUp) && !self.panel.isVisible) {
            [self.panel orderFrontRegardless];
        }
        [self emitJSCall:@"onVoiceLive" dict:@{
            @"rms": @(rms),
            @"text": txt,
            @"listening_ui": @(jarvisWake || inFollowUp),
            @"follow_up": @(inFollowUp)
        }];
    }

    // Final utterance dispatch
    if (isFinal && vseq != self.lastHandledFinalSeq && txt.length > 0) {
        BOOL speakingNow = [[NSFileManager defaultManager] fileExistsAtPath:self.speakingLockPath];
        if ([self isAbortUtterance:txt] && (speakingNow || activeGuiRun)) {
            self.lastHandledFinalSeq = vseq;
            [self dispatchBargeInStop];
            return;
        }
        if (isEcho && !isPttMsg) {
            self.lastHandledFinalSeq = vseq;
            return;
        }
        if (jarvisWake || inFollowUp || isPttMsg) {
            self.lastHandledFinalSeq = vseq;
            if (!isPttMsg && jarvisWake && wakeTail.length < 2) {
                self.followUpUntil = nowSec + 22.0;
                self.wakeLatched = YES;
                if (!self.bareWakeAcked) {
                    self.bareWakeAcked = YES;
                    NSString *clip = [self freshVoiceClipPathForNow:nowSec];
                    [self dispatchJarvisTurn:@"天枢" speak:self.ttsEnabled voiceClip:clip isPtt:NO];
                }
                return;
            }
            NSString *cmdText = (jarvisWake && wakeTail.length >= 2) ? wakeTail : txt;
            [self commitVoiceCommand:cmdText nowSec:nowSec isPtt:isPttMsg];
        }
    }
}

#pragma mark - WKScriptMessageHandler

- (void)userContentController:(WKUserContentController *)userContentController
      didReceiveScriptMessage:(WKScriptMessage *)message {
    (void)userContentController;
    NSDictionary *msg = [message.body isKindOfClass:[NSDictionary class]] ? message.body : @{};
    NSString *act = [msg[@"action"] isKindOfClass:[NSString class]] ? msg[@"action"] : @"";

    if ([act isEqualToString:@"startDrag"]) {
        NSEvent *ev = [NSApp currentEvent];
        if (ev) {
            self.panel.ignoresMouseEvents = NO;
            [self.panel performWindowDragWithEvent:ev];
            [self updateCoreCenterFromCurrentFrame];
            [self savePositionAndPrefs];
            [self updateMousePassthrough];
        }
    } else if ([act isEqualToString:@"setLensRect"]) {
        CGFloat lx = [msg[@"x"] doubleValue];
        CGFloat ly = [msg[@"y"] doubleValue];
        CGFloat lw = [msg[@"w"] doubleValue];
        CGFloat lh = [msg[@"h"] doubleValue];
        self.lensViewportRect = NSMakeRect(lx, ly, lw, lh);
        [self updateMousePassthrough];
    } else if ([act isEqualToString:@"setExpanded"]) {
        BOOL exp = [msg[@"expanded"] boolValue];
        BOOL focus = [msg[@"focusInput"] boolValue];
        if (exp && focus && !self.enrolling) {
            // Clicking the 3D orb to open HUD latches a 25s direct-speak window (no wake word required!)
            self.followUpUntil = [[NSDate date] timeIntervalSince1970] + 25.0;
            self.bareWakeAcked = YES;
            self.pendingCmdText = @"";
            self.pendingCmdDispatched = NO;
        } else if (!exp && !self.enrolling) {
            self.followUpUntil = 0.0;
            self.wakeLatched = NO;
            self.bareWakeAcked = NO;
            self.pendingCmdText = @"";
            self.pendingCmdDispatched = NO;
        }
        [self applyExpanded:exp focusInput:focus];
    } else if ([act isEqualToString:@"ask"]) {
        NSString *text = [msg[@"text"] isKindOfClass:[NSString class]] ? msg[@"text"] : @"";
        BOOL spk = msg[@"speak"] != nil ? [msg[@"speak"] boolValue] : self.ttsEnabled;
        self.panel.allowKeyFocus = NO;
        self.wakeLatched = NO;
        self.bareWakeAcked = NO;
        self.followUpUntil = 0;
        [self dispatchJarvisTurn:text speak:spk];
    } else if ([act isEqualToString:@"bargeIn"]) {
        [self dispatchBargeInStop];
    } else if ([act isEqualToString:@"setTts"]) {
        self.ttsEnabled = [msg[@"enabled"] boolValue];
        [self savePositionAndPrefs];
    } else if ([act isEqualToString:@"setTheme"]) {
        NSString *th = [msg[@"theme"] isKindOfClass:[NSString class]] ? msg[@"theme"] : @"hybrid";
        self.themeName = th;
        [self savePositionAndPrefs];
    } else if ([act isEqualToString:@"setSurface"]) {
        NSString *sf = [msg[@"surface"] isKindOfClass:[NSString class]] ? msg[@"surface"] : @"auto";
        self.surfaceMode = sf;
        [self savePositionAndPrefs];
    } else if ([act isEqualToString:@"toggleVoice"]) {
        [self toggleVoiceDaemon:[msg[@"enable"] boolValue]];
    } else if ([act isEqualToString:@"startEnroll"]) {
        [self startVoiceprintEnrollment];
    } else if ([act isEqualToString:@"redoEnroll"]) {
        [self redoPreviousEnrollStep];
    } else if ([act isEqualToString:@"cancelEnroll"]) {
        [self cancelVoiceprintEnrollment];
    } else if ([act isEqualToString:@"toggleVoiceprint"]) {
        [self setVoiceprintConfigEnabled:@([msg[@"enabled"] boolValue]) mode:nil];
    } else if ([act isEqualToString:@"openConsole"]) {
        [[NSWorkspace sharedWorkspace] openURL:[NSURL fileURLWithPath:@"/Applications/OmniPilot.app"]];
    } else if ([act isEqualToString:@"quit"]) {
        // Hide panel while keeping menu bar ✦ + ⌥Space hotkey alive!
        [self.panel orderOut:nil];
    }
}

#pragma mark - NSApplicationDelegate

- (void)webViewWebContentProcessDidTerminate:(WKWebView *)webView {
    // Under memory pressure the panel can survive a terminated WebKit renderer.
    // Reload the local UI, but never replay a command or loop on repeated failures.
    NSTimeInterval now = CACurrentMediaTime();
    if (now - self.lastRendererExit > 60) self.rendererExits = 0;
    self.lastRendererExit = now;
    [self applyExpanded:NO focusInput:NO];
    if (++self.rendererExits <= 2) {
        [webView reload];
    } else {
        [self.panel orderOut:nil];
    }
}

- (void)webView:(WKWebView *)webView didFinishNavigation:(WKNavigation *)navigation {
    (void)webView; (void)navigation;
    [self syncPanelSide];
    [self evalJS:[NSString stringWithFormat:@"window.__jarvis && window.__jarvis.setTtsStatus(%@);", self.ttsEnabled ? @"true" : @"false"]];
    [self pushAppearanceToJS];
    [self emitJSCall:@"onState" dict:@{
        @"state": @"idle",
        @"theme": self.themeName ?: @"hybrid",
        @"surface": [self effectiveSurfaceString]
    }];
    self.lastVoiceStatusCheck = 0;
    [self refreshVoiceDaemonBadgeIfNeeded];
    [self refreshVoiceprintStatus];
    [self refreshFrontmostContextAppAndPush];
    [self ensureVoiceDaemonIfInstalled];
}

- (void)applicationDidFinishLaunching:(NSNotification *)notification {
    (void)notification;
    NSString *home = NSHomeDirectory();
    self.statePath = [home stringByAppendingPathComponent:@".cache/omni-ui-pilot/jarvis_state.json"];
    self.cmdFilePath = [home stringByAppendingPathComponent:@".cache/omni-ui-pilot/jarvis_cmd.json"];
    self.voiceLivePath = [home stringByAppendingPathComponent:@".cache/omni-ui-pilot/voice_live.json"];
    self.speakingLockPath = [home stringByAppendingPathComponent:@".cache/omni-ui-pilot/jarvis_speaking.lock"];
    self.pttLockPath = [home stringByAppendingPathComponent:@".cache/omni-ui-pilot/ptt_active.lock"];
    self.activeRunLockPath = [home stringByAppendingPathComponent:@".cache/omni-ui-pilot/omni_active_run.lock"];
    self.defaultClipPath = [NSString stringWithFormat:@"/tmp/omni-voice-latest-%d.wav", (int)getuid()];
    self.posConfigPath = [home stringByAppendingPathComponent:@".config/omni-ui-pilot/jarvis_pos.json"];
    self.pidFilePath = [NSString stringWithFormat:@"/tmp/omni-jarvis-hud-%d.pid", (int)getuid()];
    self.sockPath = [NSString stringWithFormat:@"/tmp/omni-ui-pilot-%d.sock", (int)getuid()];
    self.vpMode = @"standard";
    [self enforceSingleInstance];
    self.positionQueue = dispatch_queue_create("com.omnipilot.jarvis.position", DISPATCH_QUEUE_SERIAL);
    [[NSFileManager defaultManager] removeItemAtPath:self.pttLockPath error:nil];
    [self setupEditMenu];
    [self setupStatusBarMenu];
    [self registerGlobalHotkeys];
    [self loadSavedPositionAndPrefs];

    [[NSDistributedNotificationCenter defaultCenter] addObserver:self
                                                        selector:@selector(onSystemAppearanceChanged:)
                                                            name:@"AppleInterfaceThemeChangedNotification"
                                                          object:nil];
    [[[NSWorkspace sharedWorkspace] notificationCenter] addObserver:self
                                                           selector:@selector(onWorkspaceAppActivated:)
                                                               name:NSWorkspaceDidActivateApplicationNotification
                                                             object:nil];

    self.isExpanded = NO;
    NSRect initFrame = [self frameForExpanded:NO];

    self.panel = [[JarvisPanel alloc] initWithContentRect:initFrame
                                                styleMask:(NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel)
                                                  backing:NSBackingStoreBuffered
                                                    defer:NO];
    self.panel.allowKeyFocus = NO;
    self.panel.opaque = NO;
    self.panel.backgroundColor = [NSColor clearColor];
    self.panel.hasShadow = NO;
    self.panel.movable = NO;
    self.panel.hidesOnDeactivate = NO;
    self.panel.level = NSFloatingWindowLevel;
    self.panel.collectionBehavior = (NSWindowCollectionBehaviorCanJoinAllSpaces |
                                     NSWindowCollectionBehaviorFullScreenAuxiliary |
                                     NSWindowCollectionBehaviorStationary);

    WKWebViewConfiguration *cfg = [[WKWebViewConfiguration alloc] init];
    [cfg.userContentController addScriptMessageHandler:self name:@"jarvis"];
    self.webView = [[WKWebView alloc] initWithFrame:NSMakeRect(0, 0, initFrame.size.width, initFrame.size.height)
                                      configuration:cfg];
    self.webView.navigationDelegate = self;
    [self.webView setValue:@NO forKey:@"drawsBackground"];
    self.webView.autoresizingMask = (NSViewWidthSizable | NSViewHeightSizable);
    self.panel.contentView = self.webView;

    NSString *htmlPath = [self resolveHtmlPath];
    NSURL *baseFileURL = [NSURL fileURLWithPath:htmlPath];
    NSURLComponents *uc = [NSURLComponents componentsWithURL:baseFileURL resolvingAgainstBaseURL:NO];
    uc.queryItems = @[
        [NSURLQueryItem queryItemWithName:@"side" value:(self.sideIsLeft ? @"left" : @"right")],
        [NSURLQueryItem queryItemWithName:@"surface" value:[self effectiveSurfaceString]],
        [NSURLQueryItem queryItemWithName:@"theme" value:(self.themeName ?: @"hybrid")],
    ];
    NSURL *loadURL = uc.URL ?: baseFileURL;
    [self.webView loadFileURL:loadURL allowingReadAccessToURL:[baseFileURL URLByDeletingLastPathComponent]];
    [self.panel orderFrontRegardless];
    [self updateMousePassthrough];

    // Zero-latency native 120Hz event-driven drag, 0ms click, outside-click auto-dismiss & click-through toggle
    __weak typeof(self) weakSelf = self;
    NSEventMask moveMask = (NSEventMaskMouseMoved | NSEventMaskLeftMouseDown | NSEventMaskLeftMouseDragged | NSEventMaskLeftMouseUp | NSEventMaskRightMouseDown | NSEventMaskRightMouseUp);
    self.globalMouseMonitor = [NSEvent addGlobalMonitorForEventsMatchingMask:moveMask handler:^(NSEvent * _Nonnull ev) {
        [weakSelf handleNativeMouseEvent:ev isLocal:NO];
    }];
    NSEventMask localMask = (NSEventMaskMouseMoved | NSEventMaskLeftMouseDown | NSEventMaskLeftMouseDragged | NSEventMaskLeftMouseUp | NSEventMaskRightMouseDown);
    self.localMouseMonitor = [NSEvent addLocalMonitorForEventsMatchingMask:localMask handler:^NSEvent * _Nullable(NSEvent * _Nonnull ev) {
        return [weakSelf handleNativeMouseEvent:ev isLocal:YES];
    }];

    // Fast 50ms voice & state poll (~0.15% CPU on M2 — never misses rapid ASR finalization!)
    self.pollTimer = [NSTimer scheduledTimerWithTimeInterval:0.05
                                                      target:self
                                                    selector:@selector(pollFiles:)
                                                    userInfo:nil
                                                     repeats:YES];
}

- (void)applicationDidResignActive:(NSNotification *)notification {
    (void)notification;
    [self dismissPopoverIfOutsidePoint:[NSEvent mouseLocation]];
}

- (void)applicationWillTerminate:(NSNotification *)notification {
    (void)notification;
    if (self.globalMouseMonitor) { [NSEvent removeMonitor:self.globalMouseMonitor]; self.globalMouseMonitor = nil; }
    if (self.localMouseMonitor) { [NSEvent removeMonitor:self.localMouseMonitor]; self.localMouseMonitor = nil; }
    [self.pollTimer invalidate];
    if (self.positionQueue) dispatch_sync(self.positionQueue, ^{});
    [self.collapseTimer invalidate];
    [self.shrinkAfterCollapseTimer invalidate];
    if (self.hotKeyOptSpace) UnregisterEventHotKey(self.hotKeyOptSpace);
    if (self.hotKeyCmdShiftJ) UnregisterEventHotKey(self.hotKeyCmdShiftJ);
    [[NSDistributedNotificationCenter defaultCenter] removeObserver:self];
    [[[NSWorkspace sharedWorkspace] notificationCenter] removeObserver:self];
    [[NSFileManager defaultManager] removeItemAtPath:self.pttLockPath error:nil];
    [[NSFileManager defaultManager] removeItemAtPath:[NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot/vp_enrolling.lock"] error:nil];
    [[NSFileManager defaultManager] removeItemAtPath:[NSHomeDirectory() stringByAppendingPathComponent:@".cache/omni-ui-pilot/jarvis_hud.pid"] error:nil];
    [[NSFileManager defaultManager] removeItemAtPath:self.pidFilePath error:nil];
}

@end

int main(int argc, const char *argv[]) {
    (void)argc; (void)argv;
    @autoreleasepool {
        signal(SIGTERM, handleTermSignal);
        signal(SIGINT, handleTermSignal);
        NSApplication *app = [NSApplication sharedApplication];
        [app setActivationPolicy:NSApplicationActivationPolicyAccessory];
        gHudApp = [[JarvisHUDApp alloc] init];
        app.delegate = gHudApp;
        [app run];
    }
    return 0;
}
