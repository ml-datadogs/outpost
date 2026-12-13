import Foundation

struct BridgePayload: Codable {
    let ok: Bool
    let status: PublicStatus?
    let telegramUrl: String?
    let error: String?
}

struct PublicStatus: Codable {
    let generatedAt: String
    let generatedTs: Double
    let source: String
    let overall: String
    let services: [ServiceItem]
    let accounts: [AccountItem]

    var overallTitle: String {
        switch overall {
        case "ok":
            return "Всё в норме"
        case "attention":
            return "Скоро оплата"
        case "warning":
            if services.contains(where: { $0.status == "ru_blocked" }) {
                return "РФ: сбой Surge"
            }
            if services.contains(where: { $0.status == "degraded" }) {
                return "Частично доступен"
            }
            return "Скоро оплата"
        case "critical":
            return "Нужно внимание"
        default:
            return "Нет данных"
        }
    }

    var sourceLabel: String {
        source == "k8s-prod" ? "k8s-prod 24/7" : "Локально · до деплоя k8s"
    }

    /// Compact suffix rendered next to the menu bar icon only when action/attention is needed.
    var menuBarBadge: String {
        if overall == "ok" {
            return ""
        }
        let downCount = services.filter { $0.status == "down" }.count
        if downCount > 0 {
            return " \(downCount)!"
        }
        if accounts.contains(where: { $0.severity == "depleted" || $0.severity == "critical_24h" }) {
            return " <1ч"
        }
        if services.contains(where: { $0.status == "ru_blocked" }) {
            return " РФ"
        }
        let warnAccounts = accounts.filter {
            ["warn_3d", "warn_7d", "shortfall_early", "card_heads_up"].contains($0.severity)
        }
        if !warnAccounts.isEmpty {
            let days = warnAccounts.compactMap { $0.runwayDays }.min()
            if let days {
                return " \(max(0, Int(days.rounded())))д"
            }
            return " $"
        }
        if services.contains(where: { $0.status == "degraded" }) {
            return " ~"
        }
        return ""
    }

    var surgeServices: [ServiceItem] {
        let order = ["iproyal-nl-ai": 0, "warsaw-snell": 1, "singapore-snell": 2]
        return services
            .filter { $0.group == "surge" }
            .sorted { (order[$0.id] ?? 99) < (order[$1.id] ?? 99) }
    }

    var happServices: [ServiceItem] {
        let order = ["hostkey100337": 0, "timeweb-amsterdam": 1, "iproyal-happ": 2, "happ-feed": 3]
        return services
            .filter { $0.group != "surge" }
            .sorted {
                let l = order[$0.id] ?? 99
                let r = order[$1.id] ?? 99
                return l == r ? $0.id < $1.id : l < r
            }
    }
}

struct ServiceItem: Codable, Identifiable {
    let id: String
    let label: String
    let role: String
    let status: String
    let k8sOk: Bool?
    let k8sLatencyMs: Double?
    let k8sDetail: String?
    let macOk: Bool?
    let macLatencyMs: Double?
    let macFresh: Bool
    let macDetail: String?

    var group: String {
        ["iproyal-nl-ai", "warsaw-snell", "singapore-snell"].contains(id) ? "surge" : "happ"
    }

    var displayTitle: String {
        switch id {
        case "iproyal-nl-ai":
            return "🇳🇱 IPRoyal · Нидерланды"
        case "warsaw-snell":
            return "🇵🇱 Варшава · Snell"
        case "singapore-snell":
            return "🇸🇬 Сингапур · Snell"
        case "hostkey100337":
            return "🇳🇱 Hostkey · Амстердам"
        case "timeweb-amsterdam":
            return "🇳🇱 Timeweb · Амстердам"
        case "iproyal-happ":
            return "🇪🇺 IPRoyal · Пул Happ"
        case "happ-feed":
            return "📡 Подписка Happ"
        default:
            return label
        }
    }

    var cleanRole: String {
        switch id {
        case "iproyal-nl-ai":
            return "AI · Claude · Stripe"
        case "warsaw-snell":
            return "Основной выход"
        case "singapore-snell":
            return "Резервный выход"
        case "hostkey100337":
            return "Happ Reality"
        case "timeweb-amsterdam":
            return "Резервный VPS"
        case "iproyal-happ":
            return "5 прокси NL / DE"
        case "happ-feed":
            return "outpost.dirtyinfra.xyz"
        default:
            return role
        }
    }

    private var poolFraction: (ok: Int, total: Int)? {
        guard let detail = k8sDetail else { return nil }
        let token = detail.split(separator: " ").first.map(String.init) ?? ""
        let parts = token.split(separator: "/")
        guard parts.count == 2, let ok = Int(parts[0]), let total = Int(parts[1]) else {
            return nil
        }
        return (ok, total)
    }

    func singleLatencyText(source: String) -> String? {
        guard status == "up" else { return nil }
        if macFresh, macOk == true, let macMs = macLatencyMs {
            if source == "k8s-prod", let k8sMs = k8sLatencyMs {
                return "РФ \(Int(macMs.rounded())) · ЕС \(Int(k8sMs.rounded())) мс"
            }
            return "\(Int(macMs.rounded())) мс"
        }
        if let frac = poolFraction, let k8sMs = k8sLatencyMs {
            return "\(frac.ok)/\(frac.total) · \(Int(k8sMs.rounded())) мс"
        }
        if let k8sMs = k8sLatencyMs {
            if source == "local", (id == "warsaw-snell" || id == "singapore-snell"), k8sMs < 25 {
                return "TCP ОК"
            }
            return "\(Int(k8sMs.rounded())) мс"
        }
        return nil
    }

    var alertPillText: String? {
        switch status {
        case "ru_blocked":
            return "РФ таймаут"
        case "degraded":
            if let frac = poolFraction {
                return "\(frac.ok) из \(frac.total) ОК"
            }
            return "Нестабилен"
        case "down":
            if let frac = poolFraction {
                return "0 из \(frac.total) ОК"
            }
            return "Недоступен"
        default:
            return nil
        }
    }

    func tooltipText(source: String) -> String {
        var parts: [String] = ["\(label) — \(cleanRole)"]
        if let k8sDetail, !k8sDetail.isEmpty {
            let prefix = source == "k8s-prod" ? "k8s-prod" : "Проверка"
            if let k8sLatencyMs {
                parts.append("\(prefix): \(k8sDetail) (\(Int(k8sLatencyMs.rounded())) мс)")
            } else {
                parts.append("\(prefix): \(k8sDetail)")
            }
        }
        if macFresh {
            let macState = macOk == true ? "ОК" : (macDetail ?? "сбой")
            if let macLatencyMs {
                parts.append("Surge (РФ): \(macState) (\(Int(macLatencyMs.rounded())) мс)")
            } else {
                parts.append("Surge (РФ): \(macState)")
            }
        }
        return parts.joined(separator: "\n")
    }
}

struct AccountItem: Codable, Identifiable {
    let provider: String
    let title: String
    let severity: String
    let headline: String
    let balance: String?
    let currency: String
    let due: String?
    let required: String?
    let shortfall: String?
    let runwayHours: Double?
    let runwayDays: Double?
    let method: String
    let payUrl: String
    let recommendedTopup: String
    let stale: Bool?

    var id: String { provider }

    var shortMethod: String {
        if method.contains("Зарубежная Visa") {
            return "Visa · авто"
        }
        if method.contains("СБП") && method.contains("РФ") {
            return "СБП · карта РФ"
        }
        return method
    }

    var calmSummary: String {
        if headline.contains("₽/д"), let idx = headline.range(of: " (")?.lowerBound {
            return String(headline[..<idx])
        }
        return headline
    }

    var runwayProgress: Double {
        if let days = runwayDays {
            return min(1.0, max(0.05, days / 30.0))
        }
        return severity == "ok" ? 1.0 : 0.15
    }
}
