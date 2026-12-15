import AppKit
import ApplicationServices
import CoreGraphics
import Foundation
import ImageIO
import ScreenCaptureKit
import UniformTypeIdentifiers

private func value(_ element: AXUIElement, _ name: String) -> CFTypeRef? {
    var result: CFTypeRef?
    guard AXUIElementCopyAttributeValue(element, name as CFString, &result) == .success else {
        return nil
    }
    return result
}

private func children(_ element: AXUIElement) -> [AXUIElement] {
    value(element, kAXChildrenAttribute as String) as? [AXUIElement] ?? []
}

private func stringValue(_ element: AXUIElement, _ name: String) -> String {
    value(element, name) as? String ?? ""
}

private func boolValue(_ element: AXUIElement, _ name: String) -> Bool {
    value(element, name) as? Bool ?? false
}

private func frame(_ element: AXUIElement) -> CGRect? {
    guard let rawPosition = value(element, kAXPositionAttribute as String),
          let rawSize = value(element, kAXSizeAttribute as String) else {
        return nil
    }
    let position = rawPosition as! AXValue
    let size = rawSize as! AXValue
    var origin = CGPoint.zero
    var dimensions = CGSize.zero
    guard AXValueGetValue(position, .cgPoint, &origin),
          AXValueGetValue(size, .cgSize, &dimensions),
          dimensions.width > 0,
          dimensions.height > 0 else {
        return nil
    }
    return CGRect(origin: origin, size: dimensions)
}

private func saveScreenshot(_ rect: CGRect, path: String) async throws {
    let content = try await SCShareableContent.excludingDesktopWindows(
        false,
        onScreenWindowsOnly: true
    )
    guard let display = content.displays.first(where: {
        $0.displayID == CGMainDisplayID()
    }) ?? content.displays.first else {
        throw UIError("macOS did not expose a display to ScreenCaptureKit.")
    }
    let crop = rect.intersection(display.frame)
    guard !crop.isNull, crop.width > 0, crop.height > 0 else {
        throw UIError("The requested UI screenshot is outside the visible display.")
    }
    let filter = SCContentFilter(
        display: display,
        excludingApplications: [],
        exceptingWindows: []
    )
    let configuration = SCStreamConfiguration()
    configuration.sourceRect = CGRect(
        x: crop.minX - display.frame.minX,
        y: crop.minY - display.frame.minY,
        width: crop.width,
        height: crop.height
    )
    configuration.width = max(1, Int(crop.width * CGFloat(display.width) / display.frame.width))
    configuration.height = max(1, Int(crop.height * CGFloat(display.height) / display.frame.height))
    configuration.showsCursor = false
    guard let image = try? await SCScreenshotManager.captureImage(
        contentFilter: filter,
        configuration: configuration
    ) else {
        throw UIError("macOS could not capture the requested UI region.")
    }
    let url = URL(fileURLWithPath: path)
    let directory = url.deletingLastPathComponent()
    try FileManager.default.createDirectory(
        at: directory,
        withIntermediateDirectories: true,
        attributes: [.posixPermissions: 0o700]
    )
    guard let destination = CGImageDestinationCreateWithURL(
        url as CFURL,
        UTType.png.identifier as CFString,
        1,
        nil
    ) else {
        throw UIError("Could not create the targeted UI screenshot.")
    }
    CGImageDestinationAddImage(destination, image, nil)
    guard CGImageDestinationFinalize(destination) else {
        throw UIError("Could not finish the targeted UI screenshot.")
    }
    _ = chmod(path, mode_t(S_IRUSR | S_IWUSR))
}

private func inspectTemplateImage(at path: String) throws -> [String: Any] {
    let url = URL(fileURLWithPath: path)
    guard let source = CGImageSourceCreateWithURL(url as CFURL, nil),
          let image = CGImageSourceCreateImageAtIndex(source, 0, nil) else {
        throw UIError("Could not decode the Record Flow template artwork.")
    }
    let width = image.width
    let height = image.height
    var pixels = [UInt8](repeating: 0, count: width * height * 4)
    let rendered = pixels.withUnsafeMutableBytes { buffer -> Bool in
        guard let context = CGContext(
            data: buffer.baseAddress,
            width: width,
            height: height,
            bitsPerComponent: 8,
            bytesPerRow: width * 4,
            space: CGColorSpaceCreateDeviceRGB(),
            bitmapInfo: CGBitmapInfo.byteOrder32Big.union(
                CGBitmapInfo(rawValue: CGImageAlphaInfo.premultipliedLast.rawValue)
            ).rawValue
        ) else {
            return false
        }
        context.interpolationQuality = .none
        context.draw(image, in: CGRect(x: 0, y: 0, width: width, height: height))
        return true
    }
    guard rendered else {
        throw UIError("Could not inspect the Record Flow template artwork.")
    }

    var transparentPixels = 0
    var antialiasedPixels = 0
    var opaquePixels = 0
    var nonBlackPixels = 0
    var minX = width
    var minY = height
    var maxX = -1
    var maxY = -1
    var strongAlpha = [UInt8](repeating: 0, count: width * height)
    for index in 0 ..< (width * height) {
        let offset = index * 4
        let alpha = pixels[offset + 3]
        if alpha == 0 {
            transparentPixels += 1
            continue
        }
        if alpha == 255 {
            opaquePixels += 1
        } else {
            antialiasedPixels += 1
        }
        if pixels[offset] > 0 || pixels[offset + 1] > 0 || pixels[offset + 2] > 0 {
            nonBlackPixels += 1
        }
        let x = index % width
        let y = index / width
        minX = min(minX, x)
        minY = min(minY, y)
        maxX = max(maxX, x)
        maxY = max(maxY, y)
        if alpha >= 128 {
            strongAlpha[index] = 1
        }
    }

    var visited = [UInt8](repeating: 0, count: width * height)
    var componentSizes: [Int] = []
    for seed in 0 ..< strongAlpha.count where strongAlpha[seed] != 0 && visited[seed] == 0 {
        visited[seed] = 1
        var stack = [seed]
        var componentSize = 0
        while let index = stack.popLast() {
            componentSize += 1
            let x = index % width
            let y = index / width
            for neighborY in max(0, y - 1) ..< min(height, y + 2) {
                let row = neighborY * width
                for neighborX in max(0, x - 1) ..< min(width, x + 2) {
                    let neighbor = row + neighborX
                    if strongAlpha[neighbor] != 0 && visited[neighbor] == 0 {
                        visited[neighbor] = 1
                        stack.append(neighbor)
                    }
                }
            }
        }
        componentSizes.append(componentSize)
    }
    componentSizes.sort(by: >)
    return [
        "path": path,
        "width": width,
        "height": height,
        "transparentPixels": transparentPixels,
        "antialiasedPixels": antialiasedPixels,
        "opaquePixels": opaquePixels,
        "nonBlackPixels": nonBlackPixels,
        "visibleBounds": maxX >= 0 ? [minX, minY, maxX + 1, maxY + 1] : [],
        "strongComponentSizes": componentSizes,
    ]
}

private func renderTemplateAppearance(
    imagePath: String,
    appearanceName: String,
    outputPath: String
) throws -> [String: Any] {
    let appearance: NSAppearance.Name
    let surface: NSColor
    switch appearanceName {
    case "light":
        appearance = .aqua
        surface = .white
    case "dark":
        appearance = .darkAqua
        surface = NSColor(calibratedWhite: 0.12, alpha: 1)
    default:
        throw UIError("Expected a light or dark template appearance.")
    }
    guard let nativeAppearance = NSAppearance(named: appearance),
          let bitmap = NSBitmapImageRep(data: try Data(contentsOf: URL(fileURLWithPath: imagePath))) else {
        throw UIError("Could not load the requested Record Flow template image.")
    }
    let template = NSImage(size: NSSize(width: 18, height: 18))
    bitmap.size = NSSize(width: 18, height: 18)
    template.addRepresentation(bitmap)
    template.isTemplate = true

    let app = NSApplication.shared
    app.setActivationPolicy(.accessory)
    let size = NSSize(width: 24, height: 24)
    let window = NSWindow(
        contentRect: NSRect(origin: .zero, size: size),
        styleMask: .borderless,
        backing: .buffered,
        defer: false
    )
    window.appearance = nativeAppearance
    window.backgroundColor = surface
    window.isOpaque = true
    window.hasShadow = false
    let content = NSView(frame: NSRect(origin: .zero, size: size))
    content.wantsLayer = true
    content.layer?.backgroundColor = surface.cgColor
    let button = NSStatusBarButton(frame: content.bounds)
    button.title = ""
    button.imagePosition = .imageOnly
    button.image = template
    button.contentTintColor = .labelColor
    button.isBordered = false
    button.isEnabled = true
    content.addSubview(button)
    window.contentView = content
    window.displayIfNeeded()
    content.displayIfNeeded()

    guard let rendered = content.bitmapImageRepForCachingDisplay(in: content.bounds) else {
        throw UIError("AppKit could not render the Record Flow menu-bar template.")
    }
    content.cacheDisplay(in: content.bounds, to: rendered)
    guard let png = rendered.representation(using: .png, properties: [:]) else {
        throw UIError("AppKit could not encode the rendered menu-bar template.")
    }
    let output = URL(fileURLWithPath: outputPath)
    try FileManager.default.createDirectory(
        at: output.deletingLastPathComponent(),
        withIntermediateDirectories: true,
        attributes: [.posixPermissions: 0o700]
    )
    try png.write(to: output, options: .atomic)
    _ = chmod(outputPath, mode_t(S_IRUSR | S_IWUSR))

    guard let renderedSource = CGImageSourceCreateWithData(png as CFData, nil),
          let renderedImage = CGImageSourceCreateImageAtIndex(renderedSource, 0, nil) else {
        throw UIError("Could not inspect the native menu-bar template rendering.")
    }
    var rgba = [UInt8](
        repeating: 0,
        count: renderedImage.width * renderedImage.height * 4
    )
    let didReadPixels = rgba.withUnsafeMutableBytes { buffer -> Bool in
        guard let context = CGContext(
            data: buffer.baseAddress,
            width: renderedImage.width,
            height: renderedImage.height,
            bitsPerComponent: 8,
            bytesPerRow: renderedImage.width * 4,
            space: CGColorSpaceCreateDeviceRGB(),
            bitmapInfo: CGBitmapInfo.byteOrder32Big.union(
                CGBitmapInfo(rawValue: CGImageAlphaInfo.premultipliedLast.rawValue)
            ).rawValue
        ) else {
            return false
        }
        context.interpolationQuality = .none
        context.draw(
            renderedImage,
            in: CGRect(x: 0, y: 0, width: renderedImage.width, height: renderedImage.height)
        )
        return true
    }
    guard didReadPixels else {
        throw UIError("Could not measure the native menu-bar template rendering.")
    }
    var darkPixels = 0
    var lightPixels = 0
    for index in 0 ..< (renderedImage.width * renderedImage.height) {
        let offset = index * 4
        let red = rgba[offset]
        let green = rgba[offset + 1]
        let blue = rgba[offset + 2]
        if red < 80 && green < 80 && blue < 80 {
            darkPixels += 1
        }
        if red > 175 && green > 175 && blue > 175 {
            lightPixels += 1
        }
    }
    window.close()
    return [
        "appearance": appearanceName,
        "path": outputPath,
        "width": renderedImage.width,
        "height": renderedImage.height,
        "darkPixels": darkPixels,
        "lightPixels": lightPixels,
    ]
}

private func surroundingFrame(
    of elements: [AXUIElement],
    padding: CGFloat
) -> CGRect? {
    let frames = elements.compactMap(frame)
    guard let first = frames.first else { return nil }
    let union = frames.dropFirst().reduce(first) { $0.union($1) }
    return union.insetBy(dx: -padding, dy: -padding)
}

private func descendants(
    of roots: [AXUIElement],
    maximumDepth: Int = 8,
    maximumElements: Int = 2_000
) -> [AXUIElement] {
    var result: [AXUIElement] = []
    var queue = roots.map { ($0, 0) }
    var visited = Set<CFHashCode>()
    while !queue.isEmpty && result.count < maximumElements {
        let (element, depth) = queue.removeFirst()
        let hash = CFHash(element)
        guard visited.insert(hash).inserted else { continue }
        result.append(element)
        guard depth < maximumDepth else { continue }
        queue.append(contentsOf: children(element).map { ($0, depth + 1) })
    }
    return result
}

private func dockItem(for app: NSRunningApplication) throws -> AXUIElement {
    guard let dockApp = NSRunningApplication.runningApplications(
        withBundleIdentifier: "com.apple.dock"
    ).first else {
        throw UIError("The Dock process is not available.")
    }
    let dock = AXUIElementCreateApplication(dockApp.processIdentifier)
    let dockItems = descendants(of: children(dock), maximumDepth: 3)
    let candidates = Set([
        app.localizedName ?? "",
        "Record Flow",
        "RecordFlow",
    ].filter { !$0.isEmpty })
    guard let item = dockItems.first(where: {
        stringValue($0, kAXRoleAttribute as String) == (kAXDockItemRole as String) &&
            candidates.contains(stringValue($0, kAXTitleAttribute as String))
    }) else {
        throw UIError("Record Flow does not have a visible Dock icon.")
    }
    return item
}

private func dockItemSummary(
    _ app: NSRunningApplication
) throws -> [String: Any] {
    let item = try dockItem(for: app)
    guard let rect = frame(item) else {
        throw UIError("The Record Flow Dock icon has no accessible screen bounds.")
    }
    return [
        "title": stringValue(item, kAXTitleAttribute as String),
        "x": rect.origin.x,
        "y": rect.origin.y,
        "width": rect.width,
        "height": rect.height,
    ]
}

private func dockMenuCaptureFrame(around icon: CGRect) -> CGRect {
    let display = CGDisplayBounds(CGMainDisplayID())
    let rect = CGRect(
        x: icon.midX - 290,
        y: icon.minY - 560,
        width: 580,
        height: 575
    )
    return rect.intersection(display)
}

private struct DockMenuObservation {
    let elements: [AXUIElement]
    let frame: CGRect?
    let hitPoints: [String: CGPoint]
}

private func postMouseClick(
    at point: CGPoint,
    button: CGMouseButton,
    downType: CGEventType,
    upType: CGEventType
) throws {
    guard CGPreflightPostEventAccess() else {
        throw UIError("macOS did not authorize a real mouse click for this test.")
    }
    let source = CGEventSource(stateID: .hidSystemState)
    guard let down = CGEvent(
        mouseEventSource: source,
        mouseType: downType,
        mouseCursorPosition: point,
        mouseButton: button
    ), let up = CGEvent(
        mouseEventSource: source,
        mouseType: upType,
        mouseCursorPosition: point,
        mouseButton: button
    ) else {
        throw UIError("macOS could not create the real mouse click.")
    }
    down.post(tap: .cghidEventTap)
    Thread.sleep(forTimeInterval: 0.04)
    up.post(tap: .cghidEventTap)
}

private func postLeftClick(at point: CGPoint) throws {
    try postMouseClick(
        at: point,
        button: .left,
        downType: .leftMouseDown,
        upType: .leftMouseUp
    )
}

private func postEscapeKey() throws {
    guard CGPreflightPostEventAccess() else {
        throw UIError("macOS did not authorize a real keyboard event for this test.")
    }
    let source = CGEventSource(stateID: .hidSystemState)
    guard let down = CGEvent(keyboardEventSource: source, virtualKey: 53, keyDown: true),
          let up = CGEvent(keyboardEventSource: source, virtualKey: 53, keyDown: false) else {
        throw UIError("macOS could not create an Escape key event.")
    }
    down.post(tap: .cghidEventTap)
    up.post(tap: .cghidEventTap)
}

private func postRightClick(at point: CGPoint) throws {
    guard CGPreflightPostEventAccess() else {
        throw UIError("macOS did not authorize a real mouse click for this test.")
    }
    let source = CGEventSource(stateID: .hidSystemState)
    guard let down = CGEvent(
        mouseEventSource: source,
        mouseType: .rightMouseDown,
        mouseCursorPosition: point,
        mouseButton: .right
    ), let up = CGEvent(
        mouseEventSource: source,
        mouseType: .rightMouseUp,
        mouseCursorPosition: point,
        mouseButton: .right
    ) else {
        throw UIError("macOS could not create the Dock right-click.")
    }
    down.post(tap: .cghidEventTap)
    Thread.sleep(forTimeInterval: 0.12)
    up.post(tap: .cghidEventTap)
    Thread.sleep(forTimeInterval: 0.15)
}

private func waitForDockContextMenu(
    iconFrame: CGRect
) -> DockMenuObservation {
    let deadline = ProcessInfo.processInfo.systemUptime + 1.5
    var observation = scanDockMenu(iconFrame: iconFrame)
    while !isDockContextMenu(observation) &&
            ProcessInfo.processInfo.systemUptime < deadline {
        Thread.sleep(forTimeInterval: 0.05)
        observation = scanDockMenu(iconFrame: iconFrame)
    }
    return observation
}

private func postLeftClickForMenuRow(at point: CGPoint) throws {
    try postMouseClick(
        at: point,
        button: .left,
        downType: .leftMouseDown,
        upType: .leftMouseUp
    )
}

private func captureDockIcon(to path: String) async throws -> [String: Any] {
    let app = try visibleBundle("com.automaticumbrella.recordflow")
    let summary = try dockItemSummary(app)
    guard let item = try? dockItem(for: app), let rect = frame(item) else {
        throw UIError("The Record Flow Dock icon has no accessible screen bounds.")
    }
    try await saveScreenshot(rect.insetBy(dx: -18, dy: -18), path: path)
    var result = summary
    result["path"] = path
    return result
}

private func scanDockMenu(
    iconFrame: CGRect,
    targetTitle: String? = nil
) -> DockMenuObservation {
    let captureFrame = dockMenuCaptureFrame(around: iconFrame)
    let system = AXUIElementCreateSystemWide()
    var rows: [AXUIElement] = []
    var rowFrames: [String: CGRect] = [:]
    var hitPoints: [String: CGPoint] = [:]
    let xValues = Array(stride(
        from: captureFrame.minX + 8,
        through: captureFrame.maxX - 8,
        by: 28
    ))
    for y in stride(
        from: captureFrame.minY + 8,
        through: min(captureFrame.maxY - 8, iconFrame.minY - 8),
        by: 5
    ) {
        for x in xValues {
            var candidate: AXUIElement?
            guard AXUIElementCopyElementAtPosition(
                system,
                Float(x),
                Float(y),
                &candidate
            ) == .success,
            let candidate,
            stringValue(candidate, kAXRoleAttribute as String) == (kAXMenuItemRole as String) else {
                continue
            }
            let title = stringValue(candidate, kAXTitleAttribute as String)
            guard !title.isEmpty else { continue }
            let sample = CGRect(x: x, y: y, width: 1, height: 1)
            if let existing = rowFrames[title] {
                rowFrames[title] = existing.union(sample)
            } else {
                rows.append(candidate)
                rowFrames[title] = sample
                hitPoints[title] = CGPoint(x: x, y: y)
            }
            if title == targetTitle {
                return DockMenuObservation(
                    elements: rows,
                    frame: combinedFrame(rowFrames.values)?.insetBy(dx: -18, dy: -12),
                    hitPoints: hitPoints
                )
            }
        }
    }
    return DockMenuObservation(
        elements: rows,
        frame: combinedFrame(rowFrames.values)?.insetBy(dx: -18, dy: -12),
        hitPoints: hitPoints
    )
}

private func isDockContextMenu(_ observation: DockMenuObservation) -> Bool {
    let titles = Set(menuRows(observation.elements).map { $0["title"] as? String ?? "" })
    return titles.contains("Quit") && titles.contains("Hide") &&
        titles.contains("Show All Windows") &&
        titles.contains("Audio Input") &&
        titles.contains(where: { $0.hasPrefix("Record Flow —") }) &&
        titles.contains(where: { $0.hasPrefix("New Recording") })
}

private func showDockMenu(
    for app: NSRunningApplication,
    targetTitle: String? = nil
) throws -> DockMenuObservation {
    let item = try dockItem(for: app)
    guard let iconFrame = frame(item) else {
        throw UIError("The Record Flow Dock icon has no accessible screen bounds.")
    }
    var lastObservation = scanDockMenu(iconFrame: iconFrame)
    for _ in 0 ..< 4 {
        if isDockContextMenu(lastObservation) {
            if let targetTitle,
               !lastObservation.elements.contains(where: {
                   stringValue($0, kAXTitleAttribute as String) == targetTitle
               }) {
                throw UIError("The visible Dock menu has no item titled “\(targetTitle)”.")
            }
            return lastObservation
        }

        try postRightClick(at: CGPoint(x: iconFrame.midX, y: iconFrame.midY))
        lastObservation = waitForDockContextMenu(iconFrame: iconFrame)
    }
    let titles = menuRows(lastObservation.elements).compactMap { $0["title"] as? String }
    throw UIError(
        "The physical Dock right-click did not expose Record Flow’s contextual menu "
            + "(visible rows: \(titles))."
    )
}

private func combinedFrame<S: Sequence>(_ frames: S) -> CGRect? where S.Element == CGRect {
    frames.reduce(nil as CGRect?) { current, next in
        current.map { $0.union(next) } ?? next
    }
}

private func menuRows(_ elements: [AXUIElement]) -> [[String: Any]] {
    elements.compactMap { element in
        guard stringValue(element, kAXRoleAttribute as String) == (kAXMenuItemRole as String) else {
            return nil
        }
        let title = stringValue(element, kAXTitleAttribute as String)
        guard !title.isEmpty else { return nil }
        var row: [String: Any] = [
            "title": title,
            "enabled": boolValue(element, kAXEnabledAttribute as String),
            "selected": !stringValue(element, kAXMenuItemMarkCharAttribute as String).isEmpty,
        ]
        let nestedElements = descendants(of: children(element), maximumDepth: 5)
        let submenuItems = nestedElements.filter {
            stringValue($0, kAXRoleAttribute as String) == (kAXMenuItemRole as String)
        }
        if !submenuItems.isEmpty {
            row["submenu"] = menuRows(submenuItems)
        }
        return row
    }
}

private func selectDockSubmenuItem(
    parentTitle: String,
    itemTitle: String,
    in app: NSRunningApplication
) throws -> [String: Any] {
    let observation = try showDockMenu(for: app, targetTitle: parentTitle)
    guard let parent = observation.elements.first(where: {
        stringValue($0, kAXRoleAttribute as String) == (kAXMenuItemRole as String) &&
            stringValue($0, kAXTitleAttribute as String) == parentTitle
    }) else {
        throw UIError("The Dock menu has no submenu titled “\(parentTitle)”.")
    }
    let nested = descendants(of: children(parent), maximumDepth: 7)
    guard let item = nested.first(where: {
        stringValue($0, kAXRoleAttribute as String) == (kAXMenuItemRole as String) &&
            stringValue($0, kAXTitleAttribute as String) == itemTitle
    }) else {
        throw UIError("The “\(parentTitle)” submenu has no item titled “\(itemTitle)”.")
    }
    guard boolValue(item, kAXEnabledAttribute as String) else {
        throw UIError("The Dock submenu item “\(itemTitle)” is disabled.")
    }
    guard AXUIElementPerformAction(item, kAXPressAction as CFString) == .success else {
        throw UIError("macOS did not activate the Dock submenu item “\(itemTitle)”.")
    }
    return ["clicked": itemTitle, "parent": parentTitle]
}

private func pressDockItem(
    _ title: String,
    in app: NSRunningApplication
) throws -> [String: Any] {
    let observation = try showDockMenu(for: app, targetTitle: title)
    guard let item = observation.elements.first(where: {
        stringValue($0, kAXRoleAttribute as String) == (kAXMenuItemRole as String) &&
            stringValue($0, kAXTitleAttribute as String) == title
    }) else {
        throw UIError("The visible Dock menu has no item titled “\(title)”.")
    }
    guard boolValue(item, kAXEnabledAttribute as String) else {
        throw UIError("The Dock menu item “\(title)” is disabled.")
    }
    guard let point = observation.hitPoints[title] else {
        throw UIError("The Dock menu item “\(title)” has no verified screen hit point.")
    }
    try postLeftClickForMenuRow(at: point)
    return [
        "clicked": title,
        "x": point.x,
        "y": point.y,
    ]
}

private func stopButton() -> AXUIElement? {
    let applications = NSRunningApplication.runningApplications(
        withBundleIdentifier: "com.automaticumbrella.recordflow"
    ).filter { !$0.isTerminated && $0.processIdentifier != getpid() }
    for application in applications {
        let root = AXUIElementCreateApplication(application.processIdentifier)
        var roots: [AXUIElement] = [root]
        if let rawMenuBar = value(root, kAXMenuBarAttribute as String) {
            let menuBar = rawMenuBar as! AXUIElement
            roots.append(menuBar)
        }
        roots.append(contentsOf: children(root))
        let elements = descendants(of: roots, maximumDepth: 9, maximumElements: 4_000)
        if let match = elements.first(where: { element in
            let role = stringValue(element, kAXRoleAttribute as String)
            let label = [
                stringValue(element, kAXTitleAttribute as String),
                stringValue(element, kAXDescriptionAttribute as String),
                stringValue(element, kAXHelpAttribute as String),
                stringValue(element, kAXIdentifierAttribute as String),
            ].joined(separator: " ").lowercased()
            return label.contains("record-flow-stop-button") ||
                ((role == (kAXMenuBarItemRole as String) || role == (kAXButtonRole as String)) &&
                 label.contains("stop and save recording"))
        }) {
            return match
        }
    }
    return nil
}

private func stopButtonCandidates() -> [[String: String]] {
    let applications = NSRunningApplication.runningApplications(
        withBundleIdentifier: "com.automaticumbrella.recordflow"
    ).filter { !$0.isTerminated && $0.processIdentifier != getpid() }
    return applications.flatMap { application in
        let root = AXUIElementCreateApplication(application.processIdentifier)
        var roots: [AXUIElement] = [root]
        if let rawMenuBar = value(root, kAXMenuBarAttribute as String) {
            roots.append(rawMenuBar as! AXUIElement)
        }
        roots.append(contentsOf: children(root))
        return descendants(of: roots, maximumDepth: 9, maximumElements: 4_000)
            .compactMap { element -> [String: String]? in
                let role = stringValue(element, kAXRoleAttribute as String)
                let identifier = stringValue(element, kAXIdentifierAttribute as String)
                let title = stringValue(element, kAXTitleAttribute as String)
                let description = stringValue(element, kAXDescriptionAttribute as String)
                let help = stringValue(element, kAXHelpAttribute as String)
                guard role == (kAXMenuBarItemRole as String)
                        || role == (kAXButtonRole as String)
                        || identifier.contains("record")
                        || title.localizedCaseInsensitiveContains("record")
                        || description.localizedCaseInsensitiveContains("record") else {
                    return nil
                }
                return [
                    "role": role,
                    "identifier": identifier,
                    "title": title,
                    "description": description,
                    "help": help,
                ]
            }
    }
}

private func microphoneOffItems() -> [[String: String]] {
    var matches: [[String: String]] = []
    let applications = NSWorkspace.shared.runningApplications.filter {
        !$0.isTerminated && $0.processIdentifier != getpid()
    }
    for application in applications {
        let root = AXUIElementCreateApplication(application.processIdentifier)
        var roots: [AXUIElement] = [root]
        if let rawMenuBar = value(root, kAXMenuBarAttribute as String) {
            roots.append(rawMenuBar as! AXUIElement)
        }
        let elements = descendants(of: roots, maximumDepth: 9, maximumElements: 4_000)
        for element in elements {
            let role = stringValue(element, kAXRoleAttribute as String)
            guard role == (kAXMenuBarItemRole as String) ||
                    role == (kAXButtonRole as String) else {
                continue
            }
            let title = stringValue(element, kAXTitleAttribute as String)
            let description = stringValue(element, kAXDescriptionAttribute as String)
            let help = stringValue(element, kAXHelpAttribute as String)
            let identifier = stringValue(element, kAXIdentifierAttribute as String)
            let label = [title, description, help, identifier]
                .joined(separator: " ")
                .lowercased()
            if label.contains("mic off") || label.contains("microphone off") {
                matches.append([
                    "application": application.localizedName ?? "",
                    "role": role,
                    "label": [title, description, help, identifier]
                        .filter { !$0.isEmpty }
                        .joined(separator: " "),
                ])
            }
        }
    }
    return matches
}

private func pressStopButton() throws -> [String: Any] {
    guard let button = stopButton() else {
        throw UIError("The temporary Record Flow stop control is not exposed to Accessibility.")
    }
    guard boolValue(button, kAXEnabledAttribute as String) else {
        throw UIError("The temporary Record Flow stop control is disabled.")
    }
    guard let rect = frame(button) else {
        throw UIError("The temporary stop control has no accessible screen bounds.")
    }
    let point = CGPoint(x: rect.midX, y: rect.midY)
    try postLeftClick(at: point)
    return [
        "clicked": "Stop and save recording",
        "x": point.x,
        "y": point.y,
    ]
}

private func screenshotStopButton(to path: String) async throws -> [String: Any] {
    guard let button = stopButton(), let rect = frame(button) else {
        throw UIError("The temporary Record Flow stop control is not visible.")
    }
    try await saveScreenshot(rect.insetBy(dx: -12, dy: -12), path: path)
    return [
        "path": path,
        "x": rect.origin.x,
        "y": rect.origin.y,
        "width": rect.width,
        "height": rect.height,
    ]
}

private func captureDockMenu(to path: String) async throws -> [String: Any] {
    let app = try visibleBundle("com.automaticumbrella.recordflow")
    let observation = try showDockMenu(for: app)
    let rows = observation.elements.filter {
        stringValue($0, kAXRoleAttribute as String) == (kAXMenuItemRole as String) &&
            !stringValue($0, kAXTitleAttribute as String).isEmpty
    }
    guard !rows.isEmpty, let icon = frame(try dockItem(for: app)) else {
        throw UIError("The visible Dock menu has no accessible menu rows.")
    }
    // Dock contextual-menu rows have no AXPosition on current macOS releases.
    // The icon frame anchors a tightly bounded capture of the menu above it.
    let rect = observation.frame ?? dockMenuCaptureFrame(around: icon)
    try await saveScreenshot(rect, path: path)
    return [
        "path": path,
        "rows": menuRows(observation.elements),
        "rowCount": rows.count,
        "x": rect.origin.x,
        "y": rect.origin.y,
        "width": rect.width,
        "height": rect.height,
    ]
}

private func captureFinderWindow(to path: String) async throws -> [String: Any] {
    guard let finder = NSRunningApplication.runningApplications(
        withBundleIdentifier: "com.apple.finder"
    ).first(where: { !$0.isTerminated }) else {
        throw UIError("Finder is not running for the app-icon check.")
    }
    let root = AXUIElementCreateApplication(finder.processIdentifier)
    let windows = value(root, kAXWindowsAttribute as String) as? [AXUIElement] ?? []
    guard let window = windows.first(where: {
        stringValue($0, kAXTitleAttribute as String) == ".build"
    }), let rect = frame(window) else {
        throw UIError("Finder is not showing the selected Record Flow app bundle.")
    }
    try await saveScreenshot(rect, path: path)
    return [
        "path": path,
        "windowTitle": stringValue(window, kAXTitleAttribute as String),
        "x": rect.origin.x,
        "y": rect.origin.y,
        "width": rect.width,
        "height": rect.height,
    ]
}

private func pressCommandTabAndCapture(to path: String) async throws -> String? {
    guard NSRunningApplication.runningApplications(
        withBundleIdentifier: "com.automaticumbrella.recordflow"
    ).contains(where: { !$0.isTerminated }) else {
        throw UIError("Record Flow is not running for the app switcher check.")
    }
    // Record Flow intentionally has no main window. Capture the real switcher
    // from the current Finder context without requiring the windowless app to
    // become frontmost first; some macOS releases decline that activation.
    let source = CGEventSource(stateID: .hidSystemState)
    guard let commandDown = CGEvent(
        keyboardEventSource: source,
        virtualKey: CGKeyCode(55),
        keyDown: true
    ), let tabDown = CGEvent(
        keyboardEventSource: source,
        virtualKey: CGKeyCode(48),
        keyDown: true
    ), let tabUp = CGEvent(
        keyboardEventSource: source,
        virtualKey: CGKeyCode(48),
        keyDown: false
    ), let commandUp = CGEvent(
        keyboardEventSource: source,
        virtualKey: CGKeyCode(55),
        keyDown: false
    ) else {
        throw UIError("macOS could not create the Command-Tab accessibility events.")
    }
    commandDown.post(tap: .cghidEventTap)
    try await Task.sleep(nanoseconds: 80_000_000)
    tabDown.flags = .maskCommand
    tabDown.post(tap: .cghidEventTap)
    try await Task.sleep(nanoseconds: 150_000_000)
    guard let display = try await SCShareableContent.excludingDesktopWindows(
        false,
        onScreenWindowsOnly: true
    ).displays.first(where: { $0.displayID == CGMainDisplayID() }) else {
        commandUp.post(tap: .cghidEventTap)
        throw UIError("macOS did not expose the main display.")
    }
    let bounds = display.frame
    let rect = CGRect(
        x: bounds.midX - 460,
        y: bounds.midY - 180,
        width: 920,
        height: 360
    )
    do {
        try await saveScreenshot(rect, path: path)
    } catch {
        commandUp.post(tap: .cghidEventTap)
        throw error
    }
    tabUp.flags = .maskCommand
    tabUp.post(tap: .cghidEventTap)
    commandUp.post(tap: .cghidEventTap)
    return NSWorkspace.shared.frontmostApplication?.bundleIdentifier
}

private func visibleBundle(
    _ bundleIdentifier: String
) throws -> NSRunningApplication {
    guard let app = NSRunningApplication.runningApplications(
        withBundleIdentifier: bundleIdentifier
    ).first(where: { !$0.isTerminated }) else {
        throw UIError("Record Flow is not running.")
    }
    return app
}

private struct UIError: Error, CustomStringConvertible {
    let description: String
    init(_ description: String) { self.description = description }
}

private func emit(_ object: [String: Any]) {
    guard let data = try? JSONSerialization.data(
        withJSONObject: object,
        options: [.sortedKeys, .fragmentsAllowed]
    ), let string = String(data: data, encoding: .utf8) else {
        fputs("Could not encode the UI automation result.\n", stderr)
        exit(2)
    }
    print(string)
}

@main
private struct RecordFlowUI {
    static func main() async {
        do {
            guard AXIsProcessTrusted() else {
                throw UIError("This test process is not trusted for macOS Accessibility.")
            }
            guard CGPreflightPostEventAccess() else {
                throw UIError("macOS did not authorize this test process to post UI events.")
            }
            let arguments = Array(CommandLine.arguments.dropFirst())
            guard let command = arguments.first else {
                throw UIError("Expected a UI automation command.")
            }
            switch command {
            case "preflight":
                emit([
                    "accessibility": AXIsProcessTrusted(),
                    "postEvents": CGPreflightPostEventAccess(),
                    "screenCapture": CGPreflightScreenCaptureAccess(),
                ])
            case "inspect-template":
                guard arguments.count >= 2 else {
                    throw UIError("Expected the path to a Record Flow template image.")
                }
                emit(try inspectTemplateImage(at: arguments[1]))
            case "render-template":
                guard arguments.count >= 4 else {
                    throw UIError("Expected an image, light/dark appearance, and output path.")
                }
                emit(try renderTemplateAppearance(
                    imagePath: arguments[1],
                    appearanceName: arguments[2],
                    outputPath: arguments[3]
                ))
            case "dock-menu":
                let app = try visibleBundle("com.automaticumbrella.recordflow")
                let observation = try showDockMenu(for: app)
                emit([
                    "app": app.localizedName ?? "Record Flow",
                    "dockRows": menuRows(observation.elements),
                ])
            case "dock-item":
                let app = try visibleBundle("com.automaticumbrella.recordflow")
                emit(try dockItemSummary(app))
            case "capture-dock":
                guard arguments.count >= 2 else {
                    throw UIError("Expected a path for the Dock icon screenshot.")
                }
                emit(try await captureDockIcon(to: arguments[1]))
            case "capture-menu":
                guard arguments.count >= 2 else {
                    throw UIError("Expected a path for the Dock menu screenshot.")
                }
                emit(try await captureDockMenu(to: arguments[1]))
            case "dismiss-dock-menu":
                try postEscapeKey()
                emit(["dismissed": true])
            case "click-dock":
                guard arguments.count >= 2 else {
                    throw UIError("Expected the exact visible Dock menu title.")
                }
                let app = try visibleBundle("com.automaticumbrella.recordflow")
                var result = try pressDockItem(arguments[1], in: app)
                result["app"] = app.localizedName ?? "Record Flow"
                emit(result)
            case "select-audio-input":
                guard arguments.count >= 2 else {
                    throw UIError("Expected the exact visible Audio Input submenu item.")
                }
                let app = try visibleBundle("com.automaticumbrella.recordflow")
                emit(try selectDockSubmenuItem(
                    parentTitle: "Audio Input",
                    itemTitle: arguments[1],
                    in: app
                ))
            case "stop-button":
                if let button = stopButton() {
                    emit([
                        "visible": true,
                        "enabled": boolValue(button, kAXEnabledAttribute as String),
                        "title": stringValue(button, kAXTitleAttribute as String),
                        "description": stringValue(button, kAXDescriptionAttribute as String),
                        "help": stringValue(button, kAXHelpAttribute as String),
                        "identifier": stringValue(button, kAXIdentifierAttribute as String),
                    ])
                } else {
                    emit([
                        "visible": false,
                        "candidates": stopButtonCandidates(),
                    ])
                }
            case "microphone-off-items":
                emit(["items": microphoneOffItems()])
            case "click-stop":
                emit(try pressStopButton())
            case "capture-stop":
                guard arguments.count >= 2 else {
                    throw UIError("Expected a path for the temporary stop-control screenshot.")
                }
                emit(try await screenshotStopButton(to: arguments[1]))
            case "finder-select":
                guard arguments.count >= 2 else {
                    throw UIError("Expected the app bundle path to select in Finder.")
                }
                let url = URL(fileURLWithPath: arguments[1])
                guard FileManager.default.fileExists(atPath: url.path) else {
                    throw UIError("The application bundle is missing.")
                }
                NSWorkspace.shared.activateFileViewerSelecting([url])
                emit(["selectedInFinder": url.path])
            case "finder-state":
                let finder = NSRunningApplication.runningApplications(
                    withBundleIdentifier: "com.apple.finder"
                ).first
                guard let finder else {
                    throw UIError("Finder is not running.")
                }
                let root = AXUIElementCreateApplication(finder.processIdentifier)
                let windows = value(root, kAXWindowsAttribute as String) as? [AXUIElement] ?? []
                let windowInfo = windows.map { window in
                    [
                        "title": stringValue(window, kAXTitleAttribute as String),
                        "roles": descendants(of: [window], maximumDepth: 6)
                            .map { stringValue($0, kAXRoleAttribute as String) }
                            .filter { !$0.isEmpty },
                    ] as [String: Any]
                }
                emit([
                    "frontmost": NSWorkspace.shared.frontmostApplication?.bundleIdentifier ?? "",
                    "windows": windowInfo,
                ])
            case "capture-finder":
                guard arguments.count >= 2 else {
                    throw UIError("Expected a path for the Finder app-icon screenshot.")
                }
                emit(try await captureFinderWindow(to: arguments[1]))
            case "capture-switcher":
                guard arguments.count >= 2 else {
                    throw UIError("Expected a path for the Command-Tab screenshot.")
                }
                let frontmost = try await pressCommandTabAndCapture(to: arguments[1])
                emit(["path": arguments[1], "frontmostAfterSelection": frontmost ?? ""])
            case "running-apps":
                let applications = NSRunningApplication.runningApplications(
                    withBundleIdentifier: "com.automaticumbrella.recordflow"
                ).filter { !$0.isTerminated }
                emit([
                    "count": applications.count,
                    "processIDs": applications.map(\.processIdentifier),
                ])
            default:
                throw UIError("Unknown UI automation command: \(command)")
            }
        } catch {
            fputs("\(error)\n", stderr)
            exit(1)
        }
    }
}
