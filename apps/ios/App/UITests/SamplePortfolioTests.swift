import XCTest

final class SamplePortfolioTests: XCTestCase {
    @MainActor
    private func holdingsSearch(_ app: XCUIApplication) -> XCUIElement {
        app.descendants(matching: .any).matching(identifier: "Name or ticker").firstMatch
    }

    @MainActor
    func testExploreWithoutConnecting() throws {
        continueAfterFailure = false
        let app = XCUIApplication()
        app.launchArguments += ["-AppleLanguages", "(en)", "-AppleLocale", "en_GB"]
        app.launch()

        let explore = app.buttons["Explore sample portfolio"]
        let connect = app.buttons["Connect"]
        let marker = app.staticTexts["Sample data"]
        XCTAssertTrue(explore.waitForExistence(timeout: 10))
        XCTAssertTrue(connect.exists && !connect.isEnabled)
        explore.tap()

        let elements = app.descendants(matching: .any)

        func named(_ name: String) -> XCUIElementQuery {
            elements.matching(NSPredicate(format: "label CONTAINS %@", name))
        }

        func displaying(_ text: String) -> NSPredicate {
            let token = #"(?s)(?:.*[,\s])?"# + NSRegularExpression.escapedPattern(for: text) + #"(?:[,\s].*)?"#
            return NSPredicate(format: "label MATCHES %@ OR value == %@", token, text)
        }

        func checkSample(_ name: String, _ value: String) {
            let row = named(name).matching(displaying(value)).firstMatch
            XCTAssertTrue(row.waitForExistence(timeout: 5), "\(name) \(value)")
            XCTAssertTrue(marker.isHittable)
            XCTAssertFalse(app.buttons["Device"].exists)
            XCTAssertFalse(connect.exists)
        }

        func auditScreen() throws {
            if #available(iOS 17.0, *) {
                try app.performAccessibilityAudit(for: [.sufficientElementDescription, .trait, .textClipped])
            }
        }

        checkSample("Portfolio value", "£10,000.00")
        try auditScreen()
        app.tabBars.buttons["Markets"].tap()
        checkSample("Sample 100", "+1.25%")
        checkSample("Sample Volatility", "-0.50 pts")
        try auditScreen()

        app.tabBars.buttons["Holdings"].tap()
        checkSample("Juniper Rail", "£6,000.00")
        let willow = named("Willow Power").firstMatch
        XCTAssertTrue(willow.exists)
        let search = holdingsSearch(app)
        XCTAssertTrue(search.isHittable)
        search.tap()
        search.typeText("willow\n")
        XCTAssertTrue(named("Juniper Rail").firstMatch.waitForNonExistence(timeout: 5))
        XCTAssertTrue(willow.exists)
        app.buttons["Clear search"].tap()
        XCTAssertTrue(named("Juniper Rail").firstMatch.waitForExistence(timeout: 5))
        search.tap()
        search.typeText("JNR\n")
        XCTAssertEqual(search.value as? String, "JNR")
        XCTAssertTrue(willow.waitForNonExistence(timeout: 5))

        let cost = elements.matching(displaying("£5,000.00")).firstMatch
        XCTAssertFalse(cost.exists)
        let juniper = named("Juniper Rail").firstMatch
        XCTAssertTrue(juniper.isHittable)
        juniper.tap()
        XCTAssertTrue(cost.waitForExistence(timeout: 5))
        XCTAssertTrue(named("Cost").firstMatch.exists)

        app.buttons["Done"].tap()
        XCTAssertTrue(explore.waitForExistence(timeout: 5))
        XCTAssertTrue(connect.exists && !connect.isEnabled)
        XCTAssertFalse(marker.exists)
        XCTAssertFalse(app.tabBars.firstMatch.exists)
        XCTAssertFalse(juniper.exists)
        XCTAssertFalse(cost.exists)

        explore.tap()
        checkSample("Portfolio value", "£10,000.00")
        app.tabBars.buttons["Holdings"].tap()
        checkSample("Juniper Rail", "£6,000.00")
        XCTAssertTrue(willow.waitForExistence(timeout: 5))
        XCTAssertFalse(app.buttons["Clear search"].exists)
        XCTAssertFalse(cost.exists)
        try auditScreen()
        app.buttons["Done"].tap()
        XCTAssertTrue(explore.waitForExistence(timeout: 5))
        XCTAssertFalse(marker.exists)
    }

    @MainActor
    func testSampleTextGrowsWithDynamicType() {
        continueAfterFailure = false
        let app = XCUIApplication()
        var heights: [String: CGFloat] = [:]

        func checkGrowth(_ label: String) {
            let text = app.staticTexts[label].firstMatch
            if !text.exists { app.swipeUp() }
            XCTAssertTrue(text.waitForExistence(timeout: 5), label)
            let height = text.frame.height
            XCTAssertGreaterThan(height, heights[label] ?? 0, label)
            heights[label] = height
        }

        for size in ["L", "XXXL", "AccessibilityL", "AccessibilityXXXL"] {
            app.launchArguments = [
                "-AppleLanguages", "(en)", "-AppleLocale", "en_GB",
                "-UIPreferredContentSizeCategoryName", "UICTContentSizeCategory" + size,
            ]
            app.launch()
            let explore = app.buttons["Explore sample portfolio"]
            XCTAssertTrue(explore.waitForExistence(timeout: 10))
            explore.tap()
            XCTAssertTrue(app.staticTexts["Sample data"].waitForExistence(timeout: 5))
            checkGrowth("Portfolio value")
            checkGrowth("Profit and loss")
            app.tabBars.buttons["Markets"].tap()
            checkGrowth("Sample 100")
            checkGrowth("+1.25%")
            checkGrowth("2,500.00")
            app.tabBars.buttons["Holdings"].tap()
            checkGrowth("Juniper Rail")
            checkGrowth("JNR · A")
            checkGrowth("£6,000.00")
            if size == "AccessibilityXXXL" {
                let search = holdingsSearch(app)
                if !search.isHittable { app.swipeDown() }
                XCTAssertTrue(search.isHittable)
                search.tap()
                search.typeText("JNR\n")
                XCTAssertEqual(search.value as? String, "JNR")
                let clear = app.buttons["Clear search"]
                XCTAssertTrue(clear.isHittable)
                clear.tap()
                XCTAssertFalse(clear.exists)
            }
            app.terminate()
        }
    }
}
