// phial-calendar: Phial's link to the Mac's calendars (EventKit), built into Phial.app by build.sh. The server runs it
// to see when you're busy across every calendar (repeating events included, which Calendar's scripting can't expand)
// and to add or change study blocks when a missed one is rescheduled. It runs as part of Phial, so macOS asks once
// whether Phial may use your calendars.
//
//   phial-calendar events <from> <to>      every event between two Unix times, as JSON
//   phial-calendar add|update|delete       a JSON request on stdin (see below), the event back as JSON
import EventKit
import Foundation

let store = EKEventStore()
func out(_ value: Any) {
    FileHandle.standardOutput.write(try! JSONSerialization.data(withJSONObject: value))
}
func fail(_ message: String) -> Never { out(["error": message]); exit(1) }

let ready = DispatchSemaphore(value: 0)
var allowed = false
store.requestFullAccessToEvents { ok, _ in allowed = ok; ready.signal() }
ready.wait()
guard allowed else { fail("Phial isn't allowed to use your calendars: System Settings > Privacy & Security > Calendars > Phial.") }

func describe(_ e: EKEvent) -> [String: Any] {
    ["id": e.calendarItemExternalIdentifier ?? "", "local": e.eventIdentifier ?? "", "calendar": e.calendar.title,
     "title": e.title ?? "", "start": e.startDate.timeIntervalSince1970, "end": e.endDate.timeIntervalSince1970,
     "allDay": e.isAllDay, "free": e.availability == .free, "notes": e.notes ?? ""]
}
func request() -> [String: Any] {
    let data = FileHandle.standardInput.readDataToEndOfFile()
    guard let body = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { fail("expected a JSON request") }
    return body
}
func find(_ body: [String: Any]) -> EKEvent {
    guard let local = body["local"] as? String, let event = store.event(withIdentifier: local) else { fail("no such event") }
    return event
}
func apply(_ body: [String: Any], to event: EKEvent) {
    if let t = body["title"] as? String { event.title = t }
    if let n = body["notes"] as? String { event.notes = n }
    if let s = body["start"] as? Double { event.startDate = Date(timeIntervalSince1970: s) }
    if let e = body["end"] as? Double { event.endDate = Date(timeIntervalSince1970: e) }
}

let args = CommandLine.arguments
switch args.count > 1 ? args[1] : "" {
case "events":
    guard args.count == 4, let from = Double(args[2]), let to = Double(args[3]) else { fail("events <from> <to>") }
    let match = store.predicateForEvents(withStart: Date(timeIntervalSince1970: from), end: Date(timeIntervalSince1970: to), calendars: nil)
    out(store.events(matching: match).map(describe))
case "add":   // {"calendar", "title", "start", "end", "notes", "alert": minutes before}
    let body = request()
    guard let name = body["calendar"] as? String,
          let calendar = store.calendars(for: .event).first(where: { $0.title == name }) else { fail("no such calendar") }
    let event = EKEvent(eventStore: store)
    event.calendar = calendar
    apply(body, to: event)
    if let minutes = body["alert"] as? Double { event.addAlarm(EKAlarm(relativeOffset: -minutes * 60)) }
    do { try store.save(event, span: .thisEvent, commit: true) } catch { fail("couldn't save: \(error.localizedDescription)") }
    out(describe(event))
case "update":   // {"local", and any of "title", "notes", "start", "end"}
    let body = request(), event = find(body)
    apply(body, to: event)
    do { try store.save(event, span: .thisEvent, commit: true) } catch { fail("couldn't save: \(error.localizedDescription)") }
    out(describe(event))
case "delete":   // {"local"}
    let event = find(request())
    do { try store.remove(event, span: .thisEvent, commit: true) } catch { fail("couldn't delete: \(error.localizedDescription)") }
    out(["ok": true])
default:
    fail("usage: phial-calendar events <from> <to> | add | update | delete")
}
