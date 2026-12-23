#import <Cocoa/Cocoa.h>
int main(int argc, const char **argv) {
  @autoreleasepool {
    BOOL test = argc==2 && !strcmp(argv[1], "--no-open");
    NSString *source = [NSBundle.mainBundle.resourcePath stringByAppendingPathComponent:@"studio/Start.command"];
    NSString *dir = [NSProcessInfo.processInfo.environment[@"HOME"] stringByAppendingPathComponent:@"Library/Application Support/DrumScore Studio NC"];
    NSError *error = nil;
    [NSFileManager.defaultManager createDirectoryAtPath:dir withIntermediateDirectories:YES attributes:@{NSFilePosixPermissions:@0700} error:&error];
    if (error) { NSLog(@"%@",error); return 1; }
    NSString *log = [dir stringByAppendingPathComponent:@"startup.log"];
    if(![NSFileManager.defaultManager createFileAtPath:log contents:nil attributes:@{NSFilePosixPermissions:@0600}]) return 1;
    NSFileHandle *file = [NSFileHandle fileHandleForWritingAtPath:log];
    NSTask *task = [[NSTask alloc] init];
    task.executableURL = [NSURL fileURLWithPath:@"/bin/zsh"];
    task.arguments = test ? @[source,@"--no-open"] : @[source];
    task.standardOutput = file; task.standardError = file;
    if (test) {
      if (![task launchAndReturnError:&error]) return 1;
      [task waitUntilExit]; return task.terminationStatus;
    }
    NSApplication *app = [NSApplication sharedApplication];
    [app setActivationPolicy:NSApplicationActivationPolicyRegular];
    NSAlert *box = [NSAlert new];
    box.messageText = @"鼓谱工坊  ·  仅限非商用";
    box.informativeText = @"首次使用将从 PyPI 和 GitHub 下载独立的 Python 环境与视频工具，可能需要几分钟。谱面处理在本机完成。";
    [box addButtonWithTitle:@"下载并启动"]; [box addButtonWithTitle:@"取消"];
    [app activateIgnoringOtherApps:YES];
    if (![NSFileManager.defaultManager fileExistsAtPath:[dir stringByAppendingPathComponent:@"installed.lock"]] && [box runModal]!=NSAlertFirstButtonReturn) return 0;
    NSWindow *win = [[NSWindow alloc] initWithContentRect:NSMakeRect(0,0,412,112) styleMask:NSWindowStyleMaskTitled backing:NSBackingStoreBuffered defer:NO];
    win.title = @"鼓谱工坊";
    NSTextField *label = [NSTextField labelWithString:@"正在准备本机环境，完成后将自动打开浏览器…"];
    label.frame=NSMakeRect(25,60,380,24);[win.contentView addSubview:label];
    NSProgressIndicator *progress = [[NSProgressIndicator alloc] initWithFrame:NSMakeRect(25,26,360,18)];
    progress.indeterminate=YES;[win.contentView addSubview:progress];[progress startAnimation:nil];
    [win center];[win makeKeyAndOrderFront:nil];
    if ([task launchAndReturnError:&error]) {
      while(task.isRunning) {
        NSEvent *event=[app nextEventMatchingMask:NSEventMaskAny untilDate:[NSDate dateWithTimeIntervalSinceNow:.08] inMode:NSDefaultRunLoopMode dequeue:YES];
        if(event) [app sendEvent:event];[app updateWindows];
      }
      if (task.terminationStatus==0) return 0;
    }
    [win orderOut:nil];
    NSAlert *notice=[NSAlert new];notice.messageText=@"未能启动鼓谱工坊";
    notice.informativeText=[@"请检查网络和可用空间后重试。日志保存在\n" stringByAppendingString:log];
    [notice runModal];return 1;
  }
}
