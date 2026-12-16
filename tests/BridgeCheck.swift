import Foundation

@main
struct BridgeCheck {
    static func main() throws {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        let input = FileHandle.standardInput.readDataToEndOfFile()
        let payload = try decoder.decode(BridgePayload.self, from: input)
        precondition(payload.ok && payload.telegramUrl == "https://example.invalid/")
        precondition(payload.status?.services.first?.k8sOk == true)
        precondition(payload.status?.services.first?.k8sLatencyMs == 42)
        precondition(payload.status?.accounts.first?.balance == "12.34")
        precondition(payload.status?.accounts.first?.runwayDays == 3.5)
    }
}
