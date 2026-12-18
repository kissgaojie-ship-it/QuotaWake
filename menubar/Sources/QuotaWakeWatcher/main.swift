import AppKit
import Foundation

private let codexBundleIdentifier = "com.openai.codex"
private let codexDesktopExecutable = "/Applications/ChatGPT.app/Contents/MacOS/ChatGPT"
private let badgeExecutableName = "QuotaWake"

private func isCodexDesktopIdentity(bundleIdentifier: String?, executablePath: String?, isTerminated: Bool) -> Bool {
    bundleIdentifier == codexBundleIdentifier
        && executablePath == codexDesktopExecutable
        && !isTerminated
}

private func isCodexDesktopApplication(_ application: NSRunningApplication) -> Bool {
    isCodexDesktopIdentity(
        bundleIdentifier: application.bundleIdentifier,
        executablePath: application.executableURL?.standardizedFileURL.path,
        isTerminated: application.isTerminated
    )
}

private func isCodexDesktopRunning() -> Bool {
    NSWorkspace.shared.runningApplications.contains(where: isCodexDesktopApplication)
}

private final class QuotaWakeWatcher {
    private var badgeProcess: Process?
    private var workspaceObservers: [NSObjectProtocol] = []
    private var terminationSignal: DispatchSourceSignal?
    private var interruptSignal: DispatchSourceSignal?
    private var restartWorkItem: DispatchWorkItem?
    private var isShuttingDown = false

    func start() {
        observeCodexLifecycle()
        installSignalHandlers()
        reconcileBadge()
    }

    func shutdown() {
        guard !isShuttingDown else { return }
        isShuttingDown = true
        restartWorkItem?.cancel()
        restartWorkItem = nil
        let center = NSWorkspace.shared.notificationCenter
        for observer in workspaceObservers {
            center.removeObserver(observer)
        }
        workspaceObservers.removeAll()
        stopBadge()
    }

    private func observeCodexLifecycle() {
        let center = NSWorkspace.shared.notificationCenter
        workspaceObservers.append(
            center.addObserver(forName: NSWorkspace.didLaunchApplicationNotification, object: nil, queue: .main) { [weak self] _ in
                self?.handleWorkspaceChange()
            }
        )
        workspaceObservers.append(
            center.addObserver(forName: NSWorkspace.didTerminateApplicationNotification, object: nil, queue: .main) { [weak self] _ in
                self?.handleWorkspaceChange()
            }
        )
    }

    private func handleWorkspaceChange() {
        reconcileBadge()
    }

    private func reconcileBadge() {
        guard !isShuttingDown else { return }
        if isCodexDesktopRunning() {
            startBadgeIfNeeded()
        } else {
            stopBadge()
        }
    }

    private func startBadgeIfNeeded() {
        guard !isShuttingDown, badgeProcess == nil else { return }
        restartWorkItem?.cancel()
        restartWorkItem = nil

        let executableURL = Bundle.main.bundleURL
            .appendingPathComponent("Contents/MacOS")
            .appendingPathComponent(badgeExecutableName)
        let process = Process()
        process.executableURL = executableURL
        var environment = ProcessInfo.processInfo.environment
        environment["QUOTAWAKE_SUPERVISED"] = "1"
        process.environment = environment
        process.standardOutput = FileHandle.standardOutput
        process.standardError = FileHandle.standardError
        process.terminationHandler = { [weak self, weak process] _ in
            DispatchQueue.main.async {
                guard let self, let process, self.badgeProcess === process else { return }
                self.badgeProcess = nil
                if isCodexDesktopRunning() {
                    self.scheduleBadgeRestart()
                }
            }
        }

        do {
            try process.run()
            badgeProcess = process
            print("QuotaWake watcher started badge pid=\(process.processIdentifier)")
        } catch {
            fputs("QuotaWake watcher failed to start badge: \(error.localizedDescription)\n", stderr)
            scheduleBadgeRestart()
        }
    }

    private func scheduleBadgeRestart() {
        guard !isShuttingDown, restartWorkItem == nil else { return }
        let workItem = DispatchWorkItem { [weak self] in
            guard let self else { return }
            self.restartWorkItem = nil
            self.reconcileBadge()
        }
        restartWorkItem = workItem
        DispatchQueue.main.asyncAfter(deadline: .now() + 1, execute: workItem)
    }

    private func stopBadge() {
        restartWorkItem?.cancel()
        restartWorkItem = nil
        guard let process = badgeProcess else { return }
        badgeProcess = nil
        process.terminationHandler = nil
        if process.isRunning {
            process.terminate()
        }
        print("QuotaWake watcher stopped badge")
    }

    private func installSignalHandlers() {
        signal(SIGTERM, SIG_IGN)
        let terminationSignal = DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)
        terminationSignal.setEventHandler { [weak self] in
            self?.shutdown()
            CFRunLoopStop(CFRunLoopGetMain())
        }
        terminationSignal.resume()
        self.terminationSignal = terminationSignal

        signal(SIGINT, SIG_IGN)
        let interruptSignal = DispatchSource.makeSignalSource(signal: SIGINT, queue: .main)
        interruptSignal.setEventHandler { [weak self] in
            self?.shutdown()
            CFRunLoopStop(CFRunLoopGetMain())
        }
        interruptSignal.resume()
        self.interruptSignal = interruptSignal
    }
}

private func runSelfTest() -> Int32 {
    guard isCodexDesktopIdentity(
              bundleIdentifier: "com.openai.codex",
              executablePath: "/Applications/ChatGPT.app/Contents/MacOS/ChatGPT",
              isTerminated: false
          ),
          !isCodexDesktopIdentity(
              bundleIdentifier: "com.openai.codex",
              executablePath: "/Applications/ChatGPT.app/Contents/Resources/codex",
              isTerminated: false
          ),
          !isCodexDesktopIdentity(
              bundleIdentifier: "com.openai.codex",
              executablePath: "/Applications/ChatGPT.app/Contents/MacOS/ChatGPT",
              isTerminated: true
          ),
          badgeExecutableName == "QuotaWake" else {
        fputs("watcher self-test failed\n", stderr)
        return 1
    }
    print("watcher self-test passed: event-driven supervisor")
    return 0
}

if CommandLine.arguments.contains("--self-test") {
    exit(runSelfTest())
}

private let watcher = QuotaWakeWatcher()
watcher.start()
RunLoop.main.run()
watcher.shutdown()
