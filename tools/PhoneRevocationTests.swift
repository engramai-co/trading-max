import XCTest

final class PhoneRevocationTests: XCTestCase {
    @MainActor
    func testOverviewRevocation() { verifyRevocation(on: "Overview") }

    @MainActor
    func testHoldingsRevocation() { verifyRevocation(on: "Holdings") }

    @MainActor
    func testOverviewMissingDevice() { verifyRevocation(on: "Overview", missingDevice: true) }

    @MainActor
    func testHoldingsMissingDevice() { verifyRevocation(on: "Holdings", missingDevice: true) }

    @MainActor
    private func verifyRevocation(on tab: String, missingDevice: Bool = false) {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchArguments += ["-AppleLanguages", "(en)", "-AppleLocale", "en_GB"]
        if missingDevice { app.launchArguments += ["-MissingDevice"] }
        let start = ProcessInfo.processInfo.systemUptime
        func elapsed() -> TimeInterval { ProcessInfo.processInfo.systemUptime - start }
        app.launch()

        func row(_ name: String, _ amount: String) -> XCUIElement {
            let predicate = NSPredicate(format: "label CONTAINS %@ AND (label CONTAINS %@ OR value == %@)",
                                        name, amount, amount)
            return app.descendants(matching: .any).matching(predicate).firstMatch
        }

        let balance = row("Portfolio value", "£1,234.00")
        let holding = row("Synthetic Rail", "£600.00")
        XCTAssertTrue(balance.waitForExistence(timeout: 10))
        app.tabBars.buttons["Holdings"].tap()
        XCTAssertTrue(holding.waitForExistence(timeout: 5))
        if tab == "Overview" { app.tabBars.buttons[tab].tap() }
        XCTAssertTrue((tab == "Overview" ? balance : holding).isHittable)
        print("phone tab=\(tab) phase=visible elapsed=\(elapsed())")

        let ended = app.descendants(matching: .any).matching(
            NSPredicate(format: "label CONTAINS %@", "Your session ended. Connect again to register this iPhone.")
        ).firstMatch
        let budget = 60 - elapsed()
        XCTAssertGreaterThan(budget, .zero)
        XCTAssertTrue(ended.waitForExistence(timeout: budget))
        XCTAssertFalse(app.tabBars.firstMatch.exists)
        XCTAssertFalse(balance.exists)
        XCTAssertFalse(holding.exists)
        let launchToHidden = elapsed()
        print("phone tab=\(tab) phase=hidden launchToHidden=\(launchToHidden)")
        XCTAssertLessThanOrEqual(launchToHidden, 60)

        XCTAssertFalse(app.tabBars.firstMatch.waitForExistence(timeout: 3))
        XCTAssertTrue(ended.exists)
        let connect = app.buttons["Connect"]
        XCTAssertTrue(connect.exists && !connect.isEnabled)
        print("phone tab=\(tab) phase=stillRevoked")
    }
}
