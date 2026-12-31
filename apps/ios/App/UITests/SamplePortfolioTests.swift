import XCTest

final class SamplePortfolioTests: XCTestCase {
    @MainActor
    func testExploreWithoutConnecting() {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launch()

        let explore = app.buttons["Explore sample portfolio"]
        let connect = app.buttons["Connect"]
        let marker = app.staticTexts["Sample data"]
        XCTAssertTrue(explore.waitForExistence(timeout: 10))
        XCTAssertTrue(connect.exists && !connect.isEnabled)
        explore.tap()

        func checkSample(_ text: String) {
            let label = NSPredicate(format: "label CONTAINS %@", text)
            let row = app.descendants(matching: .any).matching(label).firstMatch
            XCTAssertTrue(row.waitForExistence(timeout: 5), text)
            XCTAssertTrue(marker.isHittable)
            XCTAssertFalse(app.buttons["Device"].exists)
            XCTAssertFalse(connect.exists)
        }

        checkSample("Portfolio value")
        app.tabBars.buttons["Holdings"].tap()
        checkSample("Juniper Rail")
        app.tabBars.buttons["Markets"].tap()
        checkSample("Sample 100")
        checkSample("Sample Volatility")

        app.buttons["Done"].tap()
        XCTAssertTrue(explore.waitForExistence(timeout: 5))
        XCTAssertTrue(connect.exists && !connect.isEnabled)
        XCTAssertFalse(marker.exists)
        XCTAssertFalse(app.tabBars.firstMatch.exists)
    }
}
