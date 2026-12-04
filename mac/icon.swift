// Draws Phial's 1024px icon in the "Lantern Deep" look (design/design.md): a stoppered round glass, half full of
// pale light, on a dark tile lit from above. Follows the macOS icon grid (an 824px tile with a soft shadow). Used by build.sh.
import AppKit

let size = 1024.0
let ink = NSColor(red: 0.925, green: 0.91, blue: 0.86, alpha: 1)
let spirit = NSColor(red: 0.66, green: 0.84, blue: 0.90, alpha: 1)
let image = NSImage(size: NSSize(width: size, height: size))
image.lockFocus()

// the tile, with the standard soft shadow under it
let tileRect = NSRect(x: 100, y: 100, width: 824, height: 824)
let tile = NSBezierPath(roundedRect: tileRect, xRadius: 185, yRadius: 185)
NSGraphicsContext.saveGraphicsState()
let shadow = NSShadow()
shadow.shadowColor = NSColor.black.withAlphaComponent(0.45); shadow.shadowBlurRadius = 28; shadow.shadowOffset = NSSize(width: 0, height: -12)
shadow.set()
NSColor(red: 0.03, green: 0.035, blue: 0.05, alpha: 1).setFill(); tile.fill()
NSGraphicsContext.restoreGraphicsState()
NSGraphicsContext.saveGraphicsState()
tile.addClip()
NSGradient(starting: NSColor(red: 0.12, green: 0.18, blue: 0.24, alpha: 1),
           ending: NSColor(red: 0.025, green: 0.03, blue: 0.045, alpha: 1))!.draw(in: tileRect, angle: -90)
// mist from the top and a faint glow behind the glass
NSGradient(starting: NSColor(red: 0.45, green: 0.62, blue: 0.72, alpha: 0.22), ending: .clear)!
    .draw(fromCenter: NSPoint(x: 512, y: 980), radius: 0, toCenter: NSPoint(x: 512, y: 980), radius: 520, options: [])
NSGradient(starting: spirit.withAlphaComponent(0.20), ending: .clear)!
    .draw(fromCenter: NSPoint(x: 512, y: 430), radius: 0, toCenter: NSPoint(x: 512, y: 430), radius: 330, options: [])

// the glass: one outline, a round body running up into a short neck
let c = NSPoint(x: 512, y: 430), r = 220.0, neck = 58.0, line = 15.0
let a = asin(neck / r) * 180 / .pi            // where the neck meets the body
let neckTop = 700.0
let glass = NSBezierPath()
glass.move(to: NSPoint(x: c.x + neck, y: neckTop))
glass.line(to: NSPoint(x: c.x + neck, y: c.y + r * cos(a * .pi / 180)))
glass.appendArc(withCenter: c, radius: r, startAngle: 90 - a, endAngle: 90 + a, clockwise: true)
glass.line(to: NSPoint(x: c.x - neck, y: neckTop))
glass.lineWidth = line; glass.lineJoinStyle = .round; glass.lineCapStyle = .round

// the light inside, to just over half, with one slow wave on top
NSGraphicsContext.saveGraphicsState()
let inside = NSBezierPath(ovalIn: NSRect(x: c.x - r + line, y: c.y - r + line, width: 2 * (r - line), height: 2 * (r - line)))
inside.addClip()
let level = c.y + 18
let light = NSBezierPath()
light.move(to: NSPoint(x: c.x - r, y: c.y - r)); light.line(to: NSPoint(x: c.x - r, y: level))
light.curve(to: NSPoint(x: c.x, y: level), controlPoint1: NSPoint(x: c.x - r * 0.62, y: level + 34), controlPoint2: NSPoint(x: c.x - r * 0.38, y: level + 34))
light.curve(to: NSPoint(x: c.x + r, y: level), controlPoint1: NSPoint(x: c.x + r * 0.38, y: level - 34), controlPoint2: NSPoint(x: c.x + r * 0.62, y: level - 34))
light.line(to: NSPoint(x: c.x + r, y: c.y - r)); light.close()
NSGradient(starting: spirit, ending: NSColor(red: 0.42, green: 0.64, blue: 0.74, alpha: 1))!.draw(in: light, angle: -90)
NSGraphicsContext.restoreGraphicsState()

ink.setStroke(); glass.stroke()
// a highlight on the upper left of the glass
let shine = NSBezierPath()
shine.appendArc(withCenter: c, radius: r - 52, startAngle: 118, endAngle: 158, clockwise: false)
shine.lineWidth = 13; shine.lineCapStyle = .round
ink.withAlphaComponent(0.42).setStroke(); shine.stroke()
// the stopper: a lip, then a rounded cork
let lip = NSBezierPath(roundedRect: NSRect(x: c.x - neck - 20, y: neckTop - 6, width: 2 * (neck + 20), height: 24), xRadius: 12, yRadius: 12)
ink.setFill(); lip.fill()
let cork = NSBezierPath(roundedRect: NSRect(x: c.x - neck + 14, y: neckTop + 18, width: 2 * (neck - 14), height: 62), xRadius: 18, yRadius: 18)
ink.withAlphaComponent(0.88).setFill(); cork.fill()
// three motes of dust
for (x, y, d) in [(318.0, 742.0, 12.0), (712.0, 690.0, 9.0), (676.0, 806.0, 7.0)] {
    spirit.withAlphaComponent(0.75).setFill(); NSBezierPath(ovalIn: NSRect(x: x, y: y, width: d, height: d)).fill()
}
NSGraphicsContext.restoreGraphicsState()
image.unlockFocus()

let rep = NSBitmapImageRep(data: image.tiffRepresentation!)!
try! rep.representation(using: .png, properties: [:])!.write(to: URL(fileURLWithPath: CommandLine.arguments[1]))
