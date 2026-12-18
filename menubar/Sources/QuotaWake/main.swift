import AppKit
import Foundation

private let refreshInterval: TimeInterval = 5 * 60
private let statusItemAutosaveName = "QuotaWake"

private struct UsageWindow {
    let bucketName: String
    let label: String
    let remaining: Double
    let used: Double
    let resetsAt: Date?
}

private struct UsageSnapshot {
    let planType: String?
    let windows: [UsageWindow]
    let creditsText: String?
    let resetCreditsText: String?
    let fetchedAt: Date

    var mostConstrainedWindow: UsageWindow? {
        // Newer Codex builds can return supplementary buckets (for example
        // `gpt-reserve`) alongside the main Codex allowance.  The compact
        // badge should represent the main Codex quota whenever it is present,
        // rather than turning red because an unrelated supplementary bucket
        // is exhausted.
        let primaryCodexWindows = windows.filter {
            $0.bucketName.compare("Codex", options: [.caseInsensitive]) == .orderedSame
        }
        return (primaryCodexWindows.isEmpty ? windows : primaryCodexWindows)
            .min { $0.remaining < $1.remaining }
    }
}

private enum SnapshotError: LocalizedError {
    case malformed(String)
    case queryFailed(String)

    var errorDescription: String? {
        switch self {
        case .malformed(let message), .queryFailed(let message):
            return message
        }
    }
}

private func number(_ value: Any?) -> Double? {
    if let value = value as? NSNumber { return value.doubleValue }
    if let value = value as? String { return Double(value) }
    return nil
}

private func parseSnapshot(_ data: Data) throws -> UsageSnapshot {
    guard let root = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
        throw SnapshotError.malformed("额度数据格式异常")
    }
    return try parseSnapshot(root)
}

private func parseSnapshot(_ root: [String: Any]) throws -> UsageSnapshot {
    if root["ok"] as? Bool == false {
        throw SnapshotError.queryFailed(root["error"] as? String ?? "Codex 额度查询失败")
    }

    var windows: [UsageWindow] = []
    for rawBucket in root["buckets"] as? [[String: Any]] ?? [] {
        let bucketName = rawBucket["name"] as? String ?? "Codex"
        for rawWindow in rawBucket["windows"] as? [[String: Any]] ?? [] {
            guard let remaining = number(rawWindow["remaining_percent"]) else { continue }
            let used = number(rawWindow["used_percent"]) ?? max(0, 100 - remaining)
            let resetTimestamp = number(rawWindow["resets_at"])
            windows.append(
                UsageWindow(
                    bucketName: bucketName,
                    label: rawWindow["label"] as? String ?? "额度窗口",
                    remaining: max(0, min(100, remaining)),
                    used: max(0, min(100, used)),
                    resetsAt: resetTimestamp.map { Date(timeIntervalSince1970: $0) }
                )
            )
        }
    }
    guard !windows.isEmpty else {
        throw SnapshotError.malformed("后端没有返回可显示的额度窗口")
    }

    var creditsText: String?
    if let credits = root["credits"] as? [String: Any] {
        if credits["unlimited"] as? Bool == true {
            creditsText = "Credits：无限"
        } else if let balance = credits["balance"] {
            creditsText = "Credits 余额：\(balance)"
        } else if let available = credits["hasCredits"] as? Bool {
            creditsText = available ? "Credits：可用" : "Credits：未启用"
        }
    }

    var resetCreditsText: String?
    if let resetCredits = root["rate_limit_reset_credits"] as? [String: Any],
       let count = number(resetCredits["availableCount"] ?? resetCredits["available_count"]) {
        resetCreditsText = "额度重置次数：\(Int(count)) 次可用"
    }

    let fetchedAt: Date
    if let rawDate = root["fetched_at"] as? String,
       let parsed = ISO8601DateFormatter().date(from: rawDate) {
        fetchedAt = parsed
    } else {
        fetchedAt = Date()
    }

    return UsageSnapshot(
        planType: root["plan_type"] as? String,
        windows: windows,
        creditsText: creditsText,
        resetCreditsText: resetCreditsText,
        fetchedAt: fetchedAt
    )
}

private func roundedPercent(_ value: Double) -> String {
    String(Int(value.rounded()))
}

private func percentText(_ value: Double) -> String {
    if value.rounded() == value { return "\(Int(value))%" }
    return String(format: "%.1f%%", value)
}

private func badgeColor(for remaining: Double?) -> NSColor {
    guard let remaining else { return NSColor.systemGray }
    if remaining < 20 { return NSColor.systemRed }
    if remaining < 50 { return NSColor.systemOrange }
    return NSColor.systemBlue
}

private func badgeImage(text: String, remaining: Double?) -> NSImage {
    let size = NSSize(width: 29, height: 18)
    let image = NSImage(size: size, flipped: false) { rect in
        let background = NSBezierPath(roundedRect: rect.insetBy(dx: 0.5, dy: 0.5), xRadius: 5, yRadius: 5)
        badgeColor(for: remaining).setFill()
        background.fill()

        let paragraph = NSMutableParagraphStyle()
        paragraph.alignment = .center
        let attributes: [NSAttributedString.Key: Any] = [
            .font: NSFont.monospacedDigitSystemFont(ofSize: text.count >= 3 ? 9.5 : 10.5, weight: .semibold),
            .foregroundColor: NSColor.white,
            .paragraphStyle: paragraph,
        ]
        let textRect = NSRect(x: 0, y: 2.1, width: rect.width, height: rect.height - 2)
        NSString(string: text).draw(in: textRect, withAttributes: attributes)
        return true
    }
    image.isTemplate = false
    return image
}

private enum ResumeCommand: String {
    case status = "--status"
    case tick = "--tick"
    case enable = "--enable"
    case disable = "--disable"
    case clearPaused = "--clear-paused"
    case doctor = "--doctor"
}

private enum ResumePhase: String, Decodable, CaseIterable {
    case waiting, queued, continued, paused

    var label: String {
        switch self {
        case .waiting: return "等待中"
        case .queued: return "已排队"
        case .continued: return "已继续"
        case .paused: return "已暂停"
        }
    }
}

private struct ResumeSnapshot: Decodable {
    struct Task: Decodable {
        let id: String
        let state: ResumePhase
        let detail: String
    }

    let enabled: Bool
    let summary: String
    let nextCheck: TimeInterval?
    let tasks: [Task]
    let alerts: [String]

    var counts: String {
        let grouped = Dictionary(grouping: tasks, by: \.state)
        return ResumePhase.allCases.map { "\($0.label) \(grouped[$0]?.count ?? 0)" }
            .joined(separator: " · ")
    }
}

// Mutated only on the main thread. Stop can overtake polling, but the old
// command must still drain before the next regular command can start.
private struct ResumeGate {
    private(set) var running: ResumeCommand?
    private(set) var stopping = false
    private(set) var stopRequested = false
    private var discardRunningResult = false
    var showingDialog = false
    var doctorRequested = false

    var ready: Bool { running == nil && !stopping && !showingDialog }
    var visibleCommand: ResumeCommand? { discardRunningResult ? nil : running }

    mutating func begin(_ command: ResumeCommand, enabled: Bool) -> Bool {
        if command == .disable {
            guard !stopping else { return false }
            stopRequested = true
            stopping = true
            discardRunningResult = running != nil
            return true
        }
        guard ready, !doctorRequested || command == .doctor else { return false }
        if command == .tick && (!enabled || stopRequested) { return false }
        if command == .enable && (enabled || stopRequested) { return false }
        if command == .doctor { doctorRequested = false }
        running = command
        return true
    }

    mutating func finish(_ command: ResumeCommand) -> Bool {
        if command == .disable {
            stopping = false
            return true
        }
        running = nil
        defer { discardRunningResult = false }
        return !discardRunningResult
    }

    mutating func acknowledgeOff() { stopRequested = false }
}

private struct ScriptResult {
    let data: Data
    let code: Int32

    // This optional, normalized snapshot is for the badge only. Scheduling
    // and the authorization to resume both remain the backend's decisions.
    func usageSnapshot() throws -> UsageSnapshot? {
        let root = try JSONSerialization.jsonObject(with: data) as? [String: Any]
        guard let usage = root?["usage"], !(usage is NSNull) else { return nil }
        guard let object = usage as? [String: Any] else {
            throw SnapshotError.malformed("额度数据格式异常")
        }
        return try parseSnapshot(object)
    }

    func resumeSnapshot() throws -> ResumeSnapshot {
        // A controlled failure may still carry a complete, actionable status.
        guard let value = try? JSONDecoder().decode(ResumeSnapshot.self, from: data) else {
            throw SnapshotError.queryFailed("无法读取续跑状态（退出码 \(code)）")
        }
        return value
    }
}

private func runScript(_ name: String, _ arguments: [String]) throws -> ScriptResult {
    guard let script = Bundle.main.url(forResource: name, withExtension: "py") else {
        throw SnapshotError.queryFailed("应用中缺少 \(name).py")
    }
    let process = Process()
    let output = Pipe()
    process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
    process.arguments = ["-B", script.path] + arguments
    process.standardInput = FileHandle.nullDevice
    process.standardOutput = output
    // Only structured stdout is public. Never forward raw diagnostics or
    // risk blocking another full pipe while draining stdout.
    process.standardError = FileHandle.nullDevice
    var environment = ProcessInfo.processInfo.environment
    environment["PATH"] = "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    environment["PYTHONIOENCODING"] = "utf-8"
    environment.removeValue(forKey: "PYTHONPATH")
    environment.removeValue(forKey: "PYTHONHOME")
    process.environment = environment
    try process.run()
    let data = output.fileHandleForReading.readDataToEndOfFile()
    process.waitUntilExit()
    return ScriptResult(data: data, code: process.terminationStatus)
}

private func queryUsage() throws -> UsageSnapshot {
    let result = try runScript("codex_usage", ["--json", "--timeout", "12"])
    guard !result.data.isEmpty else {
        throw SnapshotError.queryFailed("Codex 额度查询进程退出：\(result.code)")
    }
    return try parseSnapshot(result.data)
}

private func runDoctor() -> Int32 {
    do {
        let result = try runScript("autoresume", [ResumeCommand.doctor.rawValue])
        FileHandle.standardOutput.write(result.data)
        return result.code
    } catch {
        fputs("无法执行只读自检：\(error.localizedDescription)\n", stderr)
        return 1
    }
}

private func localTime(_ date: Date) -> String {
    let formatter = DateFormatter()
    formatter.locale = Locale(identifier: "zh_CN")
    formatter.dateFormat = "M月d日 HH:mm:ss"
    return formatter.string(from: date)
}

private func timeLeft(until target: Date, now: Date = Date()) -> String {
    let interval = target.timeIntervalSince(now).rounded(.up)
    guard interval > 0 else { return "已到重置时间，待核实" }
    guard let seconds = Int(exactly: interval) else { return "时间不可用" }
    let days = seconds / 86400
    let clock = String(format: "%02d:%02d:%02d", seconds / 3600 % 24, seconds / 60 % 60, seconds % 60)
    return "还剩 " + (days > 0 ? "\(days)天 " : "") + clock
}

private func compactText(_ text: String, limit: Int = 52) -> String {
    let line = text.split(whereSeparator: \.isNewline).joined(separator: " ")
    return line.count > limit ? String(line.prefix(limit)) + "…" : line
}

// One outstanding check at most, including while a doctor dialog is open.
private struct CheckSchedule {
    private(set) var due = false
    private var overdueDelay: TimeInterval = 0

    mutating func request() { due = true }
    mutating func cancel() { due = false }

    mutating func takeIfReady(_ gate: ResumeGate) -> Bool {
        guard due, gate.ready, !gate.doctorRequested, !gate.stopRequested else { return false }
        due = false
        return true
    }

    mutating func deadline(_ next: TimeInterval?, now: Date = Date()) -> Date {
        // Never fabricate a quota reset. Missing deadlines are only a fallback
        // for reading the backend again, as with the standalone usage badge.
        guard let next, next.isFinite, next > 0 else {
            overdueDelay = 0
            return now.addingTimeInterval(refreshInterval)
        }
        let date = Date(timeIntervalSince1970: next)
        if date > now {
            overdueDelay = 0
            return date
        }
        // A stale queue deadline must never cause an immediate recursive tick.
        overdueDelay = min(refreshInterval, max(5, overdueDelay * 2))
        return now.addingTimeInterval(overdueDelay)
    }
}

private final class AppDelegate: NSObject, NSApplicationDelegate, NSMenuDelegate {
    private var statusItem: NSStatusItem!
    private let menu = NSMenu()
    private var snapshot: UsageSnapshot?
    private var lastError: String?
    private var isRefreshing = false
    private var checkTimer: Timer?
    private var schedule = CheckSchedule()
    private var countdownTimer: Timer?
    private var countdowns: [(item: NSMenuItem, date: Date)] = []
    private var resume: ResumeSnapshot?
    private var resumeError: String?
    private var gate = ResumeGate()
    private var notices: [String] = []
    private var enabled: Bool { resume?.enabled == true }
    private var refreshing: Bool {
        isRefreshing || gate.visibleCommand == .tick || gate.visibleCommand == .status
    }
    // Serialize explicit edits; a slow tick or doctor never holds this queue.
    private let controls = DispatchQueue(label: "QuotaWake.controls", qos: .userInitiated)

    func applicationDidFinishLaunching(_ notification: Notification) {
        NSApp.setActivationPolicy(.accessory)
        statusItem = NSStatusBar.system.statusItem(withLength: 33)
        statusItem.autosaveName = NSStatusItem.AutosaveName(statusItemAutosaveName)
        statusItem.button?.image = badgeImage(text: "…", remaining: nil)
        statusItem.button?.imagePosition = .imageOnly
        statusItem.button?.toolTip = "Codex 剩余用量正在读取"
        menu.delegate = self
        menu.autoenablesItems = false
        statusItem.menu = menu
        statusItem.isVisible = true
        // Select exactly one source: a live tick or the standalone usage badge.
        execute(.status)
        NSWorkspace.shared.notificationCenter.addObserver(
            self, selector: #selector(refresh(_:)), name: NSWorkspace.didWakeNotification, object: nil
        )
    }

    func menuWillOpen(_ menu: NSMenu) {
        updateCountdowns()
        countdownTimer?.invalidate()
        let timer = Timer(timeInterval: 1, repeats: true) { [weak self] _ in
            self?.updateCountdowns()
        }
        RunLoop.main.add(timer, forMode: .common)
        countdownTimer = timer
    }

    func menuDidClose(_ menu: NSMenu) {
        countdownTimer?.invalidate()
        countdownTimer = nil
    }

    private func updateCountdowns() {
        for (item, date) in countdowns {
            item.title = "  重置：\(localTime(date)) · \(timeLeft(until: date))"
        }
    }

    private func cancelTimer() {
        checkTimer?.invalidate()
        checkTimer = nil
    }

    private func scheduleCheck(at next: TimeInterval?) {
        cancelTimer()
        guard !gate.stopRequested, !schedule.due else { return }
        let date = schedule.deadline(enabled ? next : nil)
        let timer = Timer(fire: date, interval: 0, repeats: false) { [weak self] timer in
            guard let self, self.checkTimer === timer else { return }
            self.checkTimer = nil
            self.refresh(nil)
        }
        checkTimer = timer
        RunLoop.main.add(timer, forMode: .common)
    }

    @objc private func refresh(_ sender: Any?) {
        // The timer, wake and manual refresh can coincide. A running tick
        // already covers all of them; otherwise remember one pending check.
        guard !refreshing, !gate.stopping, gate.visibleCommand != .enable else { return }
        if gate.stopRequested {
            if gate.ready { execute(.status) }
            return
        }
        cancelTimer()
        schedule.request()
        drainChecks()
    }

    private func drainChecks() {
        guard !isRefreshing, gate.ready else { return }
        if gate.doctorRequested {
            execute(.doctor)
        } else if schedule.takeIfReady(gate) {
            if resume == nil { execute(.status) }
            else if enabled { execute(.tick) }
            else { refreshUsage() }
        }
    }

    private func execute(_ command: ResumeCommand) {
        guard gate.begin(command, enabled: enabled) else { return }
        if command == .disable || command == .enable || command == .tick || command == .status {
            cancelTimer()
            schedule.cancel()
        }
        rebuildMenu()
        let queue: DispatchQueue
        switch command {
        case .disable, .enable, .clearPaused: queue = controls
        default: queue = .global(qos: .utility)
        }
        queue.async { [weak self] in
            let result = Result { try runScript("autoresume", [command.rawValue]) }
            DispatchQueue.main.async { [weak self] in self?.complete(command, result) }
        }
    }

    private func complete(_ command: ResumeCommand, _ result: Result<ScriptResult, Error>) {
        let current = gate.finish(command)
        if command == .doctor {
            let report: String
            switch result {
            case .success(let output):
                let text = String(decoding: output.data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
                report = "\(text)\n\n退出码：\(output.code)"
            case .failure(let error):
                report = error.localizedDescription
            }
            _ = dialog("续跑只读自检", detail: report)
        } else if current {
            do {
                let output = try result.get()
                let state = try output.resumeSnapshot()
                resume = state
                resumeError = output.code == 0 ? nil : "续跑检查未通过（退出码 \(output.code)）"
                if !state.enabled { gate.acknowledgeOff() }
                if command == .tick {
                    // Never launch a second usage process for missing or malformed
                    // badge data. Keep the last known display and its timestamp.
                    do {
                        if let usage = try output.usageSnapshot() {
                            snapshot = usage
                            lastError = nil
                        } else if output.code != 0 {
                            lastError = "复核未更新额度"
                        }
                    } catch {
                        lastError = error.localizedDescription
                    }
                    scheduleCheck(at: state.nextCheck)
                } else if (command == .status || command == .enable) && output.code == 0 {
                    schedule.request()
                } else if command == .disable && !state.enabled && snapshot == nil {
                    schedule.request()
                } else if command != .clearPaused || state.nextCheck != nil || !state.enabled {
                    scheduleCheck(at: state.nextCheck)
                }
                let newAlerts = state.alerts.filter { !notices.contains($0) }
                if !newAlerts.isEmpty {
                    notices.append(contentsOf: newAlerts)
                    NSSound.beep()
                }
            } catch {
                // A lost enable response is not evidence of an off state.
                if command == .enable || command == .status { resume = nil }
                resumeError = error.localizedDescription
                if checkTimer == nil { scheduleCheck(at: nil) }
            }
            if gate.stopRequested {
                resumeError = "未确认关闭，已停止本进程轮询，请重试关闭"
                if command == .disable { NSSound.beep() }
            }
        }
        updateStatusItem()
        rebuildMenu()
        drainChecks()
    }

    private func dialog(_ title: String, detail: String, confirm: String? = nil) -> Bool {
        gate.showingDialog = true
        defer {
            gate.showingDialog = false
            // Also drain on Cancel, when no subsequent command will complete.
            DispatchQueue.main.async { [weak self] in self?.drainChecks() }
        }
        let alert = NSAlert()
        alert.messageText = title
        alert.informativeText = detail
        if let confirm {
            alert.alertStyle = .warning
            alert.addButton(withTitle: "取消")
            alert.addButton(withTitle: confirm)
        } else {
            alert.addButton(withTitle: "好")
        }
        return alert.runModal() == .alertSecondButtonReturn
    }

    @objc private func enableResume() {
        guard gate.ready, !enabled, !isRefreshing,
              dialog("开启自动续跑？",
                     detail: "仅处理本机当前账号开启后的额度失败，包括已核实的工作区点数耗尽。到点先复查，只有普通额度可用、工作区限制解除且能独占原会话时，才向该会话发送「继续」。不会购买点数。\n\n每个会话每小时最多 5 次。续跑可执行原任务操作，并正常消耗额度。",
                     confirm: "开启自动续跑") else { return }
        execute(.enable)
    }

    @objc private func quitApp() {
        NSApp.terminate(nil)
    }

    @objc private func disableResume() { execute(.disable) }

    @objc private func doctor() {
        gate.doctorRequested = true
        rebuildMenu()
        drainChecks()
    }

    @objc private func clearPaused() {
        guard gate.ready, dialog("清除已暂停任务？",
            detail: "仅清除已暂停的记录和锁定，不补发历史失败，也不清空过去一小时的尝试次数。",
            confirm: "清除锁定") else { return }
        execute(.clearPaused)
    }

    @objc private func acknowledgeAlerts() {
        notices.removeAll()
        updateStatusItem()
        rebuildMenu()
    }

    private func refreshUsage() {
        guard !enabled, !isRefreshing, !gate.stopRequested else { return }
        isRefreshing = true
        if snapshot == nil {
            statusItem.button?.image = badgeImage(text: "…", remaining: nil)
        }
        rebuildMenu()

        DispatchQueue.global(qos: .utility).async { [weak self] in
            let result: Result<UsageSnapshot, Error>
            do { result = .success(try queryUsage()) }
            catch { result = .failure(error) }

            DispatchQueue.main.async {
                guard let self else { return }
                self.isRefreshing = false
                guard !self.enabled else { self.drainChecks(); return }
                self.scheduleCheck(at: nil)
                switch result {
                case .success(let snapshot):
                    self.snapshot = snapshot
                    self.lastError = nil
                case .failure(let error):
                    self.lastError = error.localizedDescription
                }
                self.updateStatusItem()
                self.rebuildMenu()
                self.drainChecks()
            }
        }
    }

    private func updateStatusItem() {
        guard let button = statusItem.button else { return }
        let warning = notices.first ?? resumeError
        statusItem.length = warning == nil ? 33 : NSStatusItem.variableLength
        button.imagePosition = warning == nil ? .imageOnly : .imageLeading
        button.title = warning == nil ? "" : " ⚠"
        let usage: String
        if let window = snapshot?.mostConstrainedWindow {
            button.image = badgeImage(text: roundedPercent(window.remaining), remaining: window.remaining)
            let suffix = lastError == nil ? "" : "（上次刷新失败）"
            usage = "\(window.label)剩余 \(percentText(window.remaining))\(suffix)"
        } else {
            button.image = badgeImage(text: refreshing ? "…" : "--", remaining: nil)
            usage = lastError ?? "Codex 剩余用量暂不可用"
        }
        button.toolTip = [usage, warning ?? resume?.summary].compactMap { $0 }.joined(separator: "\n")
    }

    private func disabledItem(_ title: String) -> NSMenuItem {
        let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
        item.isEnabled = false
        return item
    }

    private func action(_ title: String, _ selector: Selector, allowed: Bool = true, key: String = "") {
        let item = NSMenuItem(title: title, action: selector, keyEquivalent: key)
        item.target = self
        item.isEnabled = allowed
        menu.addItem(item)
    }

    private func addResumeMenu() {
        menu.addItem(.separator())
        let mode: String
        switch (gate.stopping, gate.visibleCommand) {
        case (true, _): mode = "正在关闭…"
        case (_, _) where gate.stopRequested: mode = "待确认关闭"
        case (_, .enable): mode = "正在开启…"
        case (_, .tick): mode = "已开启 · 检查中"
        case (_, .clearPaused): mode = "正在清除锁定…"
        default: mode = resume == nil ? "状态未知" : (enabled ? "已开启" : "已关闭")
        }
        menu.addItem(disabledItem("自动续跑 · \(mode)"))
        if let resume {
            menu.addItem(disabledItem(resume.counts))
            if !resume.summary.isEmpty { menu.addItem(disabledItem(compactText(resume.summary))) }
            let scheduled: String
            if !enabled || gate.stopRequested { scheduled = "已停止" }
            else if gate.visibleCommand == .tick { scheduled = "正在复核" }
            else if schedule.due { scheduled = "等待当前操作完成" }
            else if let deadline = checkTimer?.fireDate { scheduled = localTime(deadline) }
            else { scheduled = "待确认" }
            menu.addItem(disabledItem("下次检查：\(scheduled)"))
            if !resume.tasks.isEmpty {
                let parent = NSMenuItem(title: "会话明细（\(resume.tasks.count)）", action: nil, keyEquivalent: "")
                let tasks = NSMenu()
                tasks.autoenablesItems = false
                for task in resume.tasks {
                    let item = disabledItem("\(task.id) · \(task.state.label) · \(compactText(task.detail, limit: 40))")
                    item.toolTip = task.detail
                    tasks.addItem(item)
                }
                parent.submenu = tasks
                menu.addItem(parent)
            }
        }
        if let error = resumeError { menu.addItem(disabledItem("⚠ \(compactText(error))")) }
        if !notices.isEmpty {
            for notice in notices {
                let item = disabledItem("⚠ \(compactText(notice))")
                item.toolTip = notice
                menu.addItem(item)
            }
            action("我知道了（仅清除提醒）", #selector(acknowledgeAlerts))
        }
        if enabled || gate.stopRequested || gate.visibleCommand == .enable || (resume == nil && resumeError != nil) {
            action("立即关闭自动续跑", #selector(disableResume), allowed: !gate.stopping)
        } else {
            action("开启自动续跑…", #selector(enableResume), allowed: resume != nil && gate.ready && !isRefreshing)
        }
        let checking = gate.doctorRequested || gate.running == .doctor
        action(checking ? "只读自检中…" : "只读自检…", #selector(doctor), allowed: !checking)
        let paused = resume?.tasks.contains { $0.state == .paused } ?? false
        action("清除已暂停任务锁定…", #selector(clearPaused), allowed: paused && gate.ready)
    }

    private func rebuildMenu() {
        countdowns.removeAll()
        menu.removeAllItems()
        menu.addItem(disabledItem("QuotaWake · Codex 剩余用量"))

        if let snapshot {
            if let plan = snapshot.planType, !plan.isEmpty {
                menu.addItem(disabledItem("账户方案：\(plan.capitalized)"))
            }
            menu.addItem(.separator())

            var previousBucket: String?
            for window in snapshot.windows {
                if previousBucket != window.bucketName {
                    menu.addItem(disabledItem(window.bucketName))
                    previousBucket = window.bucketName
                }
                menu.addItem(disabledItem("  \(window.label)：剩余 \(percentText(window.remaining))（已用 \(percentText(window.used))）"))
                if let resetsAt = window.resetsAt, resetsAt.timeIntervalSince1970 > 0 {
                    let item = disabledItem("")
                    countdowns.append((item, resetsAt))
                    menu.addItem(item)
                } else {
                    menu.addItem(disabledItem("  重置：后端未提供"))
                }
            }

            if let credits = snapshot.creditsText {
                menu.addItem(.separator())
                menu.addItem(disabledItem(credits))
            }
            if let resetCredits = snapshot.resetCreditsText {
                menu.addItem(disabledItem(resetCredits))
            }

            let updated = DateFormatter.localizedString(from: snapshot.fetchedAt, dateStyle: .none, timeStyle: .medium)
            menu.addItem(disabledItem("更新时间：\(updated)"))
        } else {
            menu.addItem(disabledItem(refreshing ? "正在读取…" : "暂时没有额度数据"))
        }

        if let lastError {
            menu.addItem(.separator())
            let compact = lastError.replacingOccurrences(of: "\n", with: " ")
            menu.addItem(disabledItem("刷新失败：\(String(compact.prefix(110)))"))
        }

        updateCountdowns()
        addResumeMenu()
        menu.addItem(.separator())
        action(refreshing ? "正在刷新…" : "立即刷新", #selector(refresh(_:)), allowed: !refreshing, key: "r")
        menu.addItem(disabledItem(enabled && !gate.stopRequested
            ? "重置前 3 分钟预检 · 到点复核 · 唤醒补查" : "仅定时刷新额度"))
        if ProcessInfo.processInfo.environment["QUOTAWAKE_SUPERVISED"] != "1" {
            action("退出 QuotaWake", #selector(quitApp), allowed: gate.ready && !isRefreshing, key: "q")
        }
    }
}

private func runSelfTest() -> Int32 {
    let fixture = #"{"ok":true,"plan_type":"plus","fetched_at":"2030-01-01T10:00:00+00:00","buckets":[{"name":"gpt-reserve","windows":[{"label":"每周窗口","remaining_percent":0,"used_percent":100,"resets_at":1893585600}]},{"name":"Codex","windows":[{"label":"每周窗口","remaining_percent":96,"used_percent":4,"resets_at":1893585600}]}],"credits":{"balance":"0"},"rate_limit_reset_credits":{"availableCount":0}}"#
    do {
        let snapshot = try parseSnapshot(Data(fixture.utf8))
        guard snapshot.mostConstrainedWindow?.remaining == 96,
              roundedPercent(snapshot.mostConstrainedWindow?.remaining ?? -1) == "96" else {
            fputs("self-test failed: wrong summary\n", stderr)
            return 1
        }
        let resumeFixture = #"{"enabled":true,"summary":"只读样例","nextCheck":1893585600,"tasks":[{"id":"01234567","state":"waiting","detail":"示例"},{"id":"12345678","state":"paused","detail":"已暂停"}],"alerts":["示例"]}"#
        let status = try ScriptResult(data: Data(resumeFixture.utf8), code: 2).resumeSnapshot()
        let now = Date(timeIntervalSince1970: 0)
        guard status.enabled && status.counts == "等待中 1 · 已排队 0 · 已继续 0 · 已暂停 1",
              status.nextCheck == 1893585600,
              timeLeft(until: now.addingTimeInterval(86401), now: now) == "还剩 1天 00:00:01",
              timeLeft(until: now, now: now) == "已到重置时间，待核实" else {
            fputs("self-test failed: resume status or countdown\n", stderr)
            return 1
        }
        var gate = ResumeGate()
        guard !gate.begin(.tick, enabled: false),
              gate.begin(.tick, enabled: true),
              !gate.begin(.tick, enabled: true),
              gate.begin(.disable, enabled: true),
              gate.finish(.disable),
              gate.visibleCommand == nil,
              !gate.ready,
              !gate.finish(.tick),
              !gate.begin(.tick, enabled: true) else {
            fputs("self-test failed: stop did not override polling\n", stderr)
            return 1
        }
        gate.acknowledgeOff()
        gate.doctorRequested = true
        guard !gate.begin(.tick, enabled: true),
              gate.begin(.doctor, enabled: true),
              !gate.begin(.tick, enabled: true),
              gate.finish(.doctor) else {
            fputs("self-test failed: polling during doctor\n", stderr)
            return 1
        }
        let tick = String(resumeFixture.dropLast()) + ",\"usage\":" + fixture + "}"
        let output = ScriptResult(data: Data(tick.utf8), code: 0)
        let missing = ScriptResult(data: Data(resumeFixture.utf8), code: 0)
        var schedule = CheckSchedule()
        guard try output.usageSnapshot()?.mostConstrainedWindow?.remaining == 96,
              try missing.usageSnapshot() == nil,
              schedule.deadline(status.nextCheck, now: now).timeIntervalSince1970 == 1893585600,
              schedule.deadline(1, now: now.addingTimeInterval(2)) == now.addingTimeInterval(7),
              schedule.deadline(1, now: now.addingTimeInterval(2)) == now.addingTimeInterval(12),
              schedule.deadline(nil, now: now) == now.addingTimeInterval(refreshInterval) else {
            fputs("self-test failed: tick usage or nextCheck\n", stderr)
            return 1
        }
        schedule.request()
        schedule.request()
        gate.showingDialog = true
        guard !schedule.takeIfReady(gate) else { return 1 }
        gate.showingDialog = false
        guard gate.begin(.doctor, enabled: true), !schedule.takeIfReady(gate),
              gate.finish(.doctor), schedule.takeIfReady(gate), !schedule.takeIfReady(gate) else {
            fputs("self-test failed: overdue check lost or repeated\n", stderr)
            return 1
        }
        print("self-test passed: badge=96, resume status, countdown, stop priority, doctor isolation, tick usage, nextCheck")
        return 0
    } catch {
        fputs("self-test failed: \(error.localizedDescription)\n", stderr)
        return 1
    }
}

// Parse the entire argument vector before initializing AppKit. In particular,
// malformed combinations never fall through to the live polling application.
switch Array(CommandLine.arguments.dropFirst()) {
case []: break
case ["--self-test"]: exit(runSelfTest())
case ["--doctor"]: exit(runDoctor())
default:
    fputs("用法：QuotaWake [--doctor | --self-test]\n", stderr)
    exit(64)
}

let application = NSApplication.shared
private let delegate = AppDelegate()
application.delegate = delegate
application.run()
