import AppKit
import SwiftUI

private let amberAccent = Color(red: 0.96, green: 0.68, blue: 0.16)

private func colorForOverall(_ overall: String?) -> Color {
    switch overall {
    case "ok":
        return .green
    case "attention":
        return amberAccent
    case "warning":
        return .orange
    case "critical":
        return .red
    default:
        return .secondary
    }
}

private func colorForService(_ status: String) -> Color {
    switch status {
    case "up":
        return .green
    case "degraded", "ru_blocked":
        return .orange
    case "down":
        return .red
    default:
        return .secondary
    }
}

private func colorForSeverity(_ severity: String) -> Color {
    switch severity {
    case "ok":
        return .green
    case "card_heads_up", "shortfall_early", "warn_7d":
        return amberAccent
    case "warn_3d":
        return .orange
    case "critical_24h", "depleted":
        return .red
    default:
        return .secondary
    }
}

struct PopoverView: View {
    @ObservedObject var store: StatusStore

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            headerView
                .padding(.horizontal, 16)
                .padding(.top, 14)
                .padding(.bottom, 11)

            Divider().opacity(0.45)

            if let status = store.payload?.status {
                VStack(alignment: .leading, spacing: 12) {
                    if !status.accounts.isEmpty {
                        accountsSection(status.accounts)
                    }
                    if !status.surgeServices.isEmpty {
                        serviceGroupSection(
                            title: "MAC · SURGE",
                            services: status.surgeServices,
                            source: status.source
                        )
                    }
                    if !status.happServices.isEmpty {
                        serviceGroupSection(
                            title: "IPHONE · HAPP И ФЛОТ",
                            services: status.happServices,
                            source: status.source
                        )
                    }
                }
                .padding(.horizontal, 16)
                .padding(.vertical, 12)
            } else {
                emptyStateView
                    .padding(20)
            }

            Divider().opacity(0.45)

            footerView
                .padding(.horizontal, 16)
                .padding(.vertical, 10)
        }
        .frame(width: 428)
        .fixedSize(horizontal: false, vertical: true)
    }

    private var headerView: some View {
        let status = store.payload?.status
        let badgeColor = colorForOverall(status?.overall)
        return HStack(alignment: .center, spacing: 10) {
            ZStack {
                RoundedRectangle(cornerRadius: 8, style: .continuous)
                    .fill(badgeColor.opacity(0.16))
                    .frame(width: 30, height: 30)
                Image(systemName: "network")
                    .font(.system(size: 14, weight: .semibold))
                    .foregroundStyle(badgeColor)
            }

            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: 7) {
                    Text("Outpost")
                        .font(.system(size: 14, weight: .semibold))
                    if let status {
                        HStack(spacing: 4) {
                            Circle()
                                .fill(badgeColor)
                                .frame(width: 6, height: 6)
                            Text(status.overallTitle)
                                .font(.system(size: 11, weight: .medium))
                                .foregroundStyle(badgeColor)
                        }
                        .padding(.horizontal, 7)
                        .padding(.vertical, 2)
                        .background(Capsule().fill(badgeColor.opacity(0.14)))
                    }
                }
                if let status {
                    Text("\(status.sourceLabel) · \(status.generatedAt)")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                } else {
                    Text(store.lastError ?? "Ожидание первой проверки…")
                        .font(.system(size: 11))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
            }

            Spacer()

            HStack(spacing: 6) {
                if let tgUrlStr = store.payload?.telegramUrl, let tgUrl = URL(string: tgUrlStr) {
                    Button {
                        NSWorkspace.shared.open(tgUrl)
                    } label: {
                        Image(systemName: "paperplane.fill")
                            .font(.system(size: 11.5, weight: .medium))
                            .frame(width: 28, height: 28)
                            .background(RoundedRectangle(cornerRadius: 7, style: .continuous).fill(Color.primary.opacity(0.08)))
                    }
                    .buttonStyle(.plain)
                    .help("Открыть бота в Telegram")
                }

                Button {
                    store.refresh(force: true, probeSurgeOnly: false)
                } label: {
                    Group {
                        if store.isRefreshing {
                            ProgressView()
                                .controlSize(.small)
                                .scaleEffect(0.75)
                        } else {
                            Image(systemName: "arrow.clockwise")
                                .font(.system(size: 11.5, weight: .semibold))
                        }
                    }
                    .frame(width: 28, height: 28)
                    .background(RoundedRectangle(cornerRadius: 7, style: .continuous).fill(Color.primary.opacity(0.08)))
                }
                .buttonStyle(.plain)
                .disabled(store.isRefreshing || store.isProbingSurge)
                .help("Проверить всё сейчас")
            }
        }
    }

    private func accountsSection(_ accounts: [AccountItem]) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text("СЧЕТА И ОПЛАТА")
                .font(.system(size: 10, weight: .semibold))
                .foregroundStyle(.secondary)
                .tracking(0.6)

            VStack(spacing: 6) {
                ForEach(accounts) { account in
                    AccountCardView(account: account)
                }
            }
        }
    }

    private func serviceGroupSection(title: String, services: [ServiceItem], source: String) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(title)
                .font(.system(size: 10, weight: .semibold))
                .foregroundStyle(.secondary)
                .tracking(0.6)

            VStack(spacing: 0) {
                ForEach(Array(services.enumerated()), id: \.element.id) { idx, svc in
                    ServiceRowView(service: svc, source: source)
                    if idx < services.count - 1 {
                        Divider()
                            .opacity(0.35)
                            .padding(.leading, 28)
                            .padding(.trailing, 12)
                    }
                }
            }
            .background(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .fill(Color.primary.opacity(0.045))
            )
            .overlay(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .strokeBorder(Color.primary.opacity(0.085), lineWidth: 0.75)
            )
        }
    }

    private var emptyStateView: some View {
        VStack(spacing: 8) {
            Image(systemName: "waveform.path.ecg")
                .font(.system(size: 24))
                .foregroundStyle(.secondary)
            Text(store.isRefreshing ? "Проверяем прокси и балансы…" : "Нет данных мониторинга")
                .font(.system(size: 12.5, weight: .medium))
            if let err = store.lastError {
                Text(err)
                    .font(.system(size: 11))
                    .foregroundStyle(.secondary)
                    .multilineTextAlignment(.center)
            }
        }
        .frame(maxWidth: .infinity)
    }

    private var footerView: some View {
        HStack(spacing: 10) {
            Button {
                store.refresh(force: false, probeSurgeOnly: true)
            } label: {
                HStack(spacing: 5) {
                    if store.isProbingSurge {
                        ProgressView()
                            .controlSize(.small)
                            .scaleEffect(0.7)
                    } else {
                        Image(systemName: "bolt.horizontal.fill")
                            .font(.system(size: 10.5))
                    }
                    Text("Surge (РФ)")
                        .font(.system(size: 11, weight: .medium))
                }
                .padding(.horizontal, 9)
                .padding(.vertical, 4.5)
                .background(RoundedRectangle(cornerRadius: 7, style: .continuous).fill(Color.primary.opacity(0.08)))
            }
            .buttonStyle(.plain)
            .disabled(store.isRefreshing || store.isProbingSurge)

            Toggle(
                "Автозапуск",
                isOn: Binding(
                    get: { store.launchAtLogin },
                    set: { store.setLaunchAtLogin($0) }
                )
            )
            .toggleStyle(.checkbox)
            .controlSize(.small)
            .font(.system(size: 11))
            .foregroundStyle(.secondary)

            Spacer()

            Button("Выйти") {
                NSApp.terminate(nil)
            }
            .buttonStyle(.plain)
            .font(.system(size: 11, weight: .medium))
            .foregroundStyle(.secondary)
        }
    }
}

private struct AccountCardView: View {
    let account: AccountItem
    @State private var isHovered = false

    var body: some View {
        if account.severity == "ok" {
            calmRowCard
        } else {
            actionRequiredCard
        }
    }

    private var calmRowCard: some View {
        Button {
            if let url = URL(string: account.payUrl), !account.payUrl.isEmpty {
                NSWorkspace.shared.open(url)
            }
        } label: {
            HStack(spacing: 7) {
                Circle()
                    .fill(Color.green)
                    .frame(width: 7, height: 7)

                Text(account.title)
                    .font(.system(size: 12.5, weight: .semibold))

                Text(account.shortMethod)
                    .font(.system(size: 10, weight: .medium))
                    .foregroundStyle(.secondary)
                    .padding(.horizontal, 6)
                    .padding(.vertical, 1.5)
                    .background(Capsule().fill(Color.primary.opacity(0.065)))

                Spacer(minLength: 6)

                Text(account.calmSummary)
                    .font(.system(size: 11.5).monospacedDigit())
                    .foregroundStyle(.secondary)
                    .lineLimit(1)

                Image(systemName: "arrow.up.right")
                    .font(.system(size: 9, weight: .semibold))
                    .foregroundStyle(Color.primary.opacity(isHovered ? 0.85 : 0.35))
            }
            .padding(.horizontal, 11)
            .padding(.vertical, 8.5)
            .contentShape(RoundedRectangle(cornerRadius: 10, style: .continuous))
            .background(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .fill(Color.primary.opacity(isHovered ? 0.085 : 0.045))
            )
            .overlay(
                RoundedRectangle(cornerRadius: 10, style: .continuous)
                    .strokeBorder(Color.primary.opacity(isHovered ? 0.16 : 0.08), lineWidth: 0.75)
            )
        }
        .buttonStyle(.plain)
        .onHover { isHovered = $0 }
        .help("\(account.title): \(account.headline)\nКлик — открыть биллинг")
    }

    private var actionRequiredCard: some View {
        let tint = colorForSeverity(account.severity)
        return VStack(alignment: .leading, spacing: 7) {
            HStack(alignment: .center, spacing: 6) {
                Circle()
                    .fill(tint)
                    .frame(width: 7, height: 7)

                Text(account.title)
                    .font(.system(size: 13, weight: .semibold))

                Text(account.shortMethod)
                    .font(.system(size: 10, weight: .medium))
                    .foregroundStyle(.secondary)
                    .padding(.horizontal, 6)
                    .padding(.vertical, 1.5)
                    .background(Capsule().fill(Color.primary.opacity(0.07)))

                Spacer(minLength: 8)

                if let url = URL(string: account.payUrl), !account.payUrl.isEmpty {
                    Button {
                        NSWorkspace.shared.open(url)
                    } label: {
                        HStack(spacing: 3.5) {
                            Text("Оплатить")
                            Image(systemName: "arrow.up.right")
                                .font(.system(size: 8.5, weight: .bold))
                        }
                        .font(.system(size: 11, weight: .semibold))
                        .foregroundStyle(tint)
                        .padding(.horizontal, 9)
                        .padding(.vertical, 4.5)
                        .background(
                            RoundedRectangle(cornerRadius: 7, style: .continuous)
                                .fill(tint.opacity(0.18))
                        )
                        .overlay(
                            RoundedRectangle(cornerRadius: 7, style: .continuous)
                                .strokeBorder(tint.opacity(0.45), lineWidth: 0.75)
                        )
                    }
                    .buttonStyle(.plain)
                }
            }

            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(account.headline)
                    .font(.system(size: 11.5).monospacedDigit())
                    .foregroundStyle(.primary.opacity(0.88))
                    .lineLimit(1)
                    .minimumScaleFactor(0.9)

                Spacer(minLength: 4)

                if !account.recommendedTopup.isEmpty {
                    Text("рек. \(account.recommendedTopup)")
                        .font(.system(size: 10, weight: .medium))
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                }
            }

            GeometryReader { geo in
                ZStack(alignment: .leading) {
                    Capsule()
                        .fill(Color.primary.opacity(0.09))
                    Capsule()
                        .fill(tint.opacity(0.85))
                        .frame(width: max(8, geo.size.width * account.runwayProgress))
                }
            }
            .frame(height: 3.5)
        }
        .padding(11)
        .background(RoundedRectangle(cornerRadius: 10, style: .continuous).fill(tint.opacity(0.085)))
        .overlay(
            RoundedRectangle(cornerRadius: 10, style: .continuous)
                .strokeBorder(tint.opacity(0.35), lineWidth: 0.75)
        )
    }
}

private struct ServiceRowView: View {
    let service: ServiceItem
    let source: String

    var body: some View {
        let dotColor = colorForService(service.status)
        HStack(alignment: .center, spacing: 9) {
            Circle()
                .fill(dotColor)
                .frame(width: 7, height: 7)

            VStack(alignment: .leading, spacing: 1) {
                Text(service.displayTitle)
                    .font(.system(size: 12.5, weight: .medium))
                if !service.cleanRole.isEmpty {
                    Text(service.cleanRole)
                        .font(.system(size: 10.5))
                        .foregroundStyle(.secondary)
                }
            }

            Spacer(minLength: 8)

            if let pill = service.alertPillText {
                Text(pill)
                    .font(.system(size: 10.5, weight: .semibold).monospacedDigit())
                    .foregroundStyle(dotColor)
                    .padding(.horizontal, 7.5)
                    .padding(.vertical, 2.5)
                    .background(Capsule().fill(dotColor.opacity(0.15)))
            } else if let lat = service.singleLatencyText(source: source) {
                Text(lat)
                    .font(.system(size: 11.5).monospacedDigit())
                    .foregroundStyle(.secondary)
            }
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 7)
        .help(service.tooltipText(source: source))
    }
}
