import XCTest

final class SamplePortfolioTests: XCTestCase {
    @MainActor
    func testExploreWithoutConnecting() throws {
        continueAfterFailure = true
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

        func auditScreen(_ tab: String) throws {
            if #available(iOS 17.0, *) {
                try app.performAccessibilityAudit(for: [.sufficientElementDescription, .trait, .textClipped, .dynamicType]) { issue in
                    print("RESULT-AUDIT tab=\(tab) control=\(issue.element?.label ?? "unknown") problem=\(issue.compactDescription) details=\(issue.detailedDescription)")
                    return false
                }
            }
        }

        checkSample("Portfolio value", "£10,000.00")
        try auditScreen("overview")
        app.tabBars.buttons["Markets"].tap()
        checkSample("Sample 100", "+1.25%")
        checkSample("Sample Volatility", "-0.50 pts")
        try auditScreen("markets")

        app.tabBars.buttons["Holdings"].tap()
        checkSample("Juniper Rail", "£6,000.00")
        let willow = named("Willow Power").firstMatch
        XCTAssertTrue(willow.exists)
        let search = app.searchFields.firstMatch
        if !search.exists || !search.isHittable { app.swipeDown() }
        XCTAssertTrue(search.isHittable)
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
        XCTAssertFalse(cost.exists)
        try auditScreen("holdings")
        app.buttons["Done"].tap()
        XCTAssertTrue(explore.waitForExistence(timeout: 5))
        XCTAssertFalse(marker.exists)
    }

    @MainActor
    func testSampleSizes() {
        let app = XCUIApplication()
        for category in ["L", "XXXL", "AccessibilityL", "AccessibilityXXXL"] {
            app.launchArguments = ["-AppleLanguages", "(en)", "-AppleLocale", "en_GB", "-UIPreferredContentSizeCategoryName", "UICTContentSizeCategory" + category]
            app.launch()
            let explore = app.buttons["Explore sample portfolio"]
            guard explore.waitForExistence(timeout: 12) else {
                XCTFail("Sample missing")
                return
            }
            explore.tap()
            XCTAssertTrue(app.staticTexts["Sample data"].waitForExistence(timeout: 6))
            print("RESULT-SCREEN category=\(category) area=\(app.frame)")
            for item in app.staticTexts.allElementsBoundByIndex {
                print("RESULT-SIZE category=\(category) label=\(item.label) area=\(item.frame)")
            }
            let heading = app.staticTexts["Profit and loss"]
            if !heading.isHittable {
                app.swipeUp()
            }
            if heading.exists {
                print("RESULT-HEADING category=\(category) area=\(heading.frame) visible=\(heading.isHittable)")
            }
            app.terminate()
        }
    }
}
