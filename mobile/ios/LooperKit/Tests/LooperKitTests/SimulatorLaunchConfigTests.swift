import Foundation
import Testing
@testable import LooperKit

@Suite("SimulatorLaunchConfig Parsing")
struct SimulatorLaunchConfigTests {
    @Test("Returns nil when no simulator flags are present")
    func ignoresRegularLaunchArguments() {
        let config = SimulatorLaunchConfig.parse(arguments: [
            "/path/to/Looper.app/Looper",
            "-AppleLanguages",
            "(en)",
        ])
        #expect(config == nil)
    }

    @Test("Parses space-separated simulator loopback pairing and tab arguments")
    func parsesSpaceSeparatedArguments() {
        let config = SimulatorLaunchConfig.parse(arguments: [
            "Looper",
            "--looper-sim-server-url", "http://127.0.0.1:8767/",
            "--looper-sim-device-id", "dev-sim-001",
            "--looper-sim-device-token", "looper_dev_simtoken123",
            "--looper-sim-initial-tab", "workbench",
        ])
        #expect(config != nil)
        #expect(config?.serverURL == URL(string: "http://127.0.0.1:8767"))
        #expect(config?.deviceId == "dev-sim-001")
        #expect(config?.deviceToken == "looper_dev_simtoken123")
        #expect(config?.initialTab == .workbench)
        #expect(config?.hasServerPairing == true)
    }

    @Test("Parses equals-delimited arguments and all supported tab aliases")
    func parsesEqualsFormAndTabs() {
        let cases: [(String, AppTab)] = [
            ("inbox", .inbox),
            ("chat", .managerChat),
            ("CHAT", .managerChat),
            ("workbench", .workbench),
            ("servers", .servers),
        ]
        for (rawTab, expectedTab) in cases {
            let config = SimulatorLaunchConfig.parse(arguments: [
                "Looper",
                "--looper-sim-server-url=http://localhost:9001",
                "--looper-sim-device-token=looper_dev_abc",
                "--looper-sim-initial-tab=\(rawTab)",
            ])
            #expect(config?.serverURL == URL(string: "http://localhost:9001"))
            #expect(config?.initialTab == expectedTab)
            #expect(config?.hasServerPairing == true)
        }
    }

    @Test("Rejects invalid or insecure public HTTP URLs while still honoring valid tab flag")
    func rejectsInsecurePublicHTTPURL() {
        let config = SimulatorLaunchConfig.parse(arguments: [
            "Looper",
            "--looper-sim-server-url", "http://example.com:8767",
            "--looper-sim-initial-tab", "inbox",
        ])
        #expect(config?.serverURL == nil)
        #expect(config?.initialTab == .inbox)
        #expect(config?.hasServerPairing == false)
    }

    @Test("Handles missing flag values and unknown tab names safely")
    func handlesIncompleteFlagsSafely() {
        let config = SimulatorLaunchConfig.parse(arguments: [
            "Looper",
            "--looper-sim-server-url",
            "--looper-sim-initial-tab", "unknown_tab",
        ])
        #expect(config == nil)
    }
}
