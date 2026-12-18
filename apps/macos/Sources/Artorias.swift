import SwiftUI

@MainActor
final class Lifecycle: NSObject, NSApplicationDelegate {
    let desktop = Desktop()
    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { false }
    func applicationShouldHandleReopen(_ sender: NSApplication, hasVisibleWindows flag: Bool) -> Bool {
        if !flag { sender.windows.first(where: { $0.canBecomeMain })?.makeKeyAndOrderFront(nil) }
        return true
    }
}

@main
struct Artorias: App {
    @NSApplicationDelegateAdaptor(Lifecycle.self) var lifecycle
    var body: some Scene {
        Window("Artorias", id: "main") {
            Workspace(desktop: lifecycle.desktop)
                .frame(minWidth: 840, minHeight: 560)
        }
        .defaultSize(width: 1140, height: 780)
        .commands {
            SidebarCommands()
            CommandGroup(replacing: .newItem) {
                Button("新会话") { lifecycle.desktop.command("new") }.keyboardShortcut("n")
                Button("聚焦输入框") { lifecycle.desktop.command("focus") }.keyboardShortcut("l")
                Button("重新连接") { Task { await lifecycle.desktop.connect() } }
                    .keyboardShortcut("r", modifiers: [.command, .shift])
            }
            CommandMenu("助理") {
                Button("常驻与自动化…") { NSWorkspace.shared.open(LocalService.url.appendingPathComponent("automations")) }
                Button("启用登录时启动服务") { Task { await lifecycle.desktop.manageService("enable-login") } }
                Button("关闭登录时启动服务") { Task { await lifecycle.desktop.manageService("disable-login") } }
                Button("停止常驻服务") { Task { await lifecycle.desktop.manageService("stop") } }
                Divider()
                Button("云端账户…") { lifecycle.desktop.command("account") }
                ForEach(Destination.sidebar) { item in
                    Button(item.title) { lifecycle.desktop.command(item.rawValue) }
                }
                Button("返回会话") { lifecycle.desktop.command("home") }
            }
            CommandGroup(replacing: .appSettings) {
                Button("模型设置…") { lifecycle.desktop.command("models") }.keyboardShortcut(",")
            }
        }
    }
}

struct Workspace: View {
    @ObservedObject var desktop: Desktop
    @FocusState private var searching: Bool

    var body: some View {
        NavigationSplitView {
            VStack(alignment: .leading, spacing: 12) {
                Label("Artorias", systemImage: "square.stack.3d.up.fill")
                    .font(.title2.bold()).foregroundStyle(.teal).padding(.top, 10)
                Button { desktop.command("new") } label: {
                    Label("新会话", systemImage: "square.and.pencil").frame(maxWidth: .infinity, alignment: .leading)
                }.controlSize(.large)
                ForEach(Destination.sidebar) { item in
                    Button { desktop.command(item.rawValue) } label: {
                        Label(item.title, systemImage: item.symbol)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(7)
                            .background(desktop.destination == item ? Color.teal.opacity(0.18) : Color.clear,
                                        in: RoundedRectangle(cornerRadius: 7))
                            .contentShape(Rectangle())
                    }.buttonStyle(.plain)
                }
                TextField("搜索会话标题", text: $desktop.query)
                    .textFieldStyle(.roundedBorder).focused($searching)
                Button("搜索会话") { searching = true }.keyboardShortcut("f").frame(height: 0).clipped()
                List {
                    Section("会话") {
                        ForEach(desktop.sessions.filter {
                            desktop.query.isEmpty || $0.title.localizedCaseInsensitiveContains(desktop.query)
                        }) { row in
                            Button { desktop.command("select", id: row.id) } label: {
                                HStack {
                                    Text(row.title).lineLimit(1)
                                    Spacer()
                                    if row.active && desktop.busy { ProgressView().controlSize(.small) }
                                }.padding(.vertical, 5).contentShape(Rectangle())
                            }
                            .buttonStyle(.plain).help(row.title)
                            .listRowBackground(row.active && desktop.destination == .home ? Color.teal.opacity(0.18) : Color.clear)
                        }
                    }
                }.listStyle(.sidebar).padding(.horizontal, -12)
                Divider()
                HStack {
                    if desktop.accountName.isEmpty {
                        Button { desktop.command("account") } label: {
                            Label("登录云端账户", systemImage: "person.crop.circle")
                        }.buttonStyle(.plain).disabled(!desktop.accountReady)
                    } else {
                        Menu {
                            Button("退出登录…") { desktop.command("account") }
                        } label: {
                            Label(desktop.accountName, systemImage: "person.crop.circle.fill")
                                .lineLimit(1)
                        }.menuStyle(.borderlessButton).help(desktop.accountName)
                    }
                    Spacer()
                    Menu {
                        Button("模型设置…") { desktop.command("models") }
                        Button("设备管理") { desktop.command("devices") }
                    } label: {
                        Label("设置", systemImage: "gearshape").labelStyle(.iconOnly)
                    }
                    .menuStyle(.borderlessButton).menuIndicator(.hidden).fixedSize().help("设置")
                }.padding(.bottom, 14)
            }
            .padding(.horizontal, 14).navigationSplitViewColumnWidth(min: 195, ideal: 246, max: 340)
            .disabled(!desktop.connected)
        } detail: {
            ZStack {
                ConversationView(desktop: desktop).opacity(desktop.connected && desktop.error == nil ? 1 : 0)
                if let message = desktop.error {
                    VStack(spacing: 16) {
                        Text(message).textSelection(.enabled)
                        HStack {
                            Button("查看日志") { NSWorkspace.shared.open(LocalService.log) }
                            Button("重新连接") { Task { await desktop.connect() } }
                        }
                    }
                } else if !desktop.connected {
                    ProgressView("正在连接本地助理…")
                }
            }
            .navigationTitle(desktop.destination.title)
            .toolbar {
                if desktop.destination != .home {
                    Button("返回会话") { desktop.command("home") }
                } else {
                    Button("项目文件", systemImage: "folder") { desktop.command("files") }
                    Button("会话权限", systemImage: "lock.shield") { desktop.command("permissions") }
                    Button("变更记录", systemImage: "clock.arrow.circlepath") { desktop.command("changes") }
                }
            }
        }
        .task { if !desktop.connected { await desktop.connect() } }
    }
}
