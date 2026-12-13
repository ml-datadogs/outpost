import Foundation

@MainActor
final class StatusStore: ObservableObject {
    @Published var payload: BridgePayload?
    @Published var isRefreshing: Bool = false
    @Published var isProbingSurge: Bool = false
    @Published var lastError: String?
    @Published var launchAtLogin: Bool

    var onStatusChange: ((PublicStatus?) -> Void)?

    private let workerQueue = DispatchQueue(label: "xyz.dirtyinfra.outpost-bar.worker", qos: .utility)
    private var timer: Timer?

    private nonisolated static let launchAgentLabel = "xyz.dirtyinfra.outpost-bar"
    private nonisolated static let primaryRepoPath = "/Users/evv/dev/projects/data-fields/outpost"

    private static var cacheURL: URL {
        let support = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
            ?? FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("Library/Application Support")
        return support.appendingPathComponent("OutpostBar/last-status.json")
    }

    private static var launchAgentURL: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/LaunchAgents/\(launchAgentLabel).plist")
    }

    init(startLoop: Bool = true) {
        self.launchAtLogin = FileManager.default.fileExists(atPath: Self.launchAgentURL.path)
        self.payload = Self.loadCache()
        if startLoop {
            refresh(force: false, probeSurgeOnly: false)
            let scheduled = Timer.scheduledTimer(withTimeInterval: 180.0, repeats: true) { [weak self] _ in
                Task { @MainActor in
                    self?.refresh(force: false, probeSurgeOnly: false)
                }
            }
            scheduled.tolerance = 15.0
            self.timer = scheduled
        }
    }

    deinit {
        timer?.invalidate()
    }

    nonisolated static func resolveRepoRoot() -> String {
        let fm = FileManager.default
        if let envRoot = ProcessInfo.processInfo.environment["OUTPOST_REPO_ROOT"],
           fm.fileExists(atPath: "\(envRoot)/outpost/menubar.py")
        {
            return envRoot
        }

        let clientConfigURL = fm.homeDirectoryForCurrentUser
            .appendingPathComponent(".config/outpost/watchdog-client.json")
        if let data = try? Data(contentsOf: clientConfigURL),
           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let cfgRoot = obj["repo_root"] as? String,
           fm.fileExists(atPath: "\(cfgRoot)/outpost/menubar.py")
        {
            return cfgRoot
        }

        if fm.fileExists(atPath: "\(primaryRepoPath)/outpost/menubar.py") {
            return primaryRepoPath
        }

        if let infoRoot = Bundle.main.object(forInfoDictionaryKey: "OutpostRepoRoot") as? String,
           !infoRoot.isEmpty,
           fm.fileExists(atPath: "\(infoRoot)/outpost/menubar.py")
        {
            return infoRoot
        }

        return primaryRepoPath
    }

    private static func loadCache() -> BridgePayload? {
        guard let data = try? Data(contentsOf: cacheURL) else { return nil }
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try? decoder.decode(BridgePayload.self, from: data)
    }

    private static func saveCache(_ data: Data) {
        let url = cacheURL
        let dir = url.deletingLastPathComponent()
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        try? data.write(to: url, options: .atomic)
        try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
    }

    nonisolated static func resolvePythonExecutable(repoRoot: String) -> String {
        let fm = FileManager.default
        let candidates = [
            "/opt/homebrew/bin/python3",
            "/usr/local/bin/python3",
            "\(repoRoot)/.venv/bin/python3",
            "\(primaryRepoPath)/.venv/bin/python3",
        ]
        for path in candidates where fm.isExecutableFile(atPath: path) {
            return path
        }
        return "/usr/bin/python3"
    }

    nonisolated static func runBridgeSync(
        repoRoot: String,
        force: Bool,
        probeSurgeOnly: Bool
    ) -> Result<(BridgePayload, Data), Error> {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: resolvePythonExecutable(repoRoot: repoRoot))
        var args = ["-m", "outpost.menubar", "--json"]
        if force {
            args.append("--force")
        } else if probeSurgeOnly {
            args.append("--probe-surge")
        }
        proc.arguments = args

        var env = ProcessInfo.processInfo.environment
        if let existing = env["PYTHONPATH"], !existing.isEmpty {
            env["PYTHONPATH"] = "\(repoRoot):\(existing)"
        } else {
            env["PYTHONPATH"] = repoRoot
        }
        proc.environment = env

        let outPipe = Pipe()
        let errPipe = Pipe()
        proc.standardOutput = outPipe
        proc.standardError = errPipe

        do {
            try proc.run()
        } catch {
            return .failure(error)
        }

        let killItem = DispatchWorkItem {
            if proc.isRunning {
                proc.terminate()
            }
        }
        DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + 45.0, execute: killItem)
        let stdoutData = outPipe.fileHandleForReading.readDataToEndOfFile()
        let stderrData = errPipe.fileHandleForReading.readDataToEndOfFile()
        proc.waitUntilExit()
        killItem.cancel()

        guard proc.terminationStatus == 0 else {
            let errText = String(data: stderrData, encoding: .utf8)?
                .trimmingCharacters(in: .whitespacesAndNewlines) ?? "python bridge failed"
            return .failure(NSError(domain: "OutpostBar", code: Int(proc.terminationStatus), userInfo: [
                NSLocalizedDescriptionKey: errText.isEmpty ? "exit \(proc.terminationStatus)" : errText,
            ]))
        }

        do {
            let decoder = JSONDecoder()
            decoder.keyDecodingStrategy = .convertFromSnakeCase
            let decoded = try decoder.decode(BridgePayload.self, from: stdoutData)
            return .success((decoded, stdoutData))
        } catch {
            return .failure(error)
        }
    }

    func refresh(force: Bool = false, probeSurgeOnly: Bool = false) {
        if isRefreshing || isProbingSurge {
            return
        }
        if probeSurgeOnly {
            isProbingSurge = true
        } else {
            isRefreshing = true
        }
        let repoRoot = Self.resolveRepoRoot()
        workerQueue.async { [weak self] in
            let outcome = Self.runBridgeSync(repoRoot: repoRoot, force: force, probeSurgeOnly: probeSurgeOnly)
            Task { @MainActor [weak self] in
                guard let self else { return }
                self.isRefreshing = false
                self.isProbingSurge = false
                switch outcome {
                case let .success((decoded, rawData)):
                    Self.saveCache(rawData)
                    self.payload = decoded
                    self.lastError = decoded.ok ? nil : (decoded.error ?? "Не настроено")
                    self.onStatusChange?(decoded.status)
                case let .failure(err):
                    self.lastError = err.localizedDescription
                }
            }
        }
    }

    func setLaunchAtLogin(_ enabled: Bool) {
        let fm = FileManager.default
        let agentURL = Self.launchAgentURL
        if enabled {
            let exePath = Bundle.main.executablePath ?? "/Applications/OutpostBar.app/Contents/MacOS/OutpostBar"
            let plist: [String: Any] = [
                "Label": Self.launchAgentLabel,
                "ProgramArguments": [exePath],
                "RunAtLoad": true,
                "KeepAlive": false,
            ]
            do {
                try fm.createDirectory(at: agentURL.deletingLastPathComponent(), withIntermediateDirectories: true)
                let data = try PropertyListSerialization.data(fromPropertyList: plist, format: .xml, options: 0)
                try data.write(to: agentURL, options: .atomic)
                launchAtLogin = true
            } catch {
                launchAtLogin = fm.fileExists(atPath: agentURL.path)
            }
        } else {
            try? fm.removeItem(at: agentURL)
            launchAtLogin = false
        }
    }
}
