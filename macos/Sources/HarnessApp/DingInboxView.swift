import SwiftUI

private struct DingPerson: Codable, Equatable {
    var target: String
    var name: String
    var prompt = ""
    var mode = "observe"
}

private struct DingRule: Codable, Equatable, Identifiable {
    var target: String
    var name: String
    var prompt = ""
    var mode = "observe"
    var kind: String
    var trigger = "at"
    var only_members = false
    var members: [DingPerson] = []
    var id: String { kind + ":" + target }
}

private struct DingConfig: Codable, Equatable {
    var paused = false
    var prompt = ""
    var rules: [DingRule] = []
}
private struct DingEdit: Encodable { let revision: Int; let settings: DingConfig }
private struct DingState: Decodable {
    struct Legacy: Decodable { let target, name: String }
    struct Item: Decodable {
        let code, title, state, reason, draft, notice: String
        let version: Int
        let created: Double
    }
    let ready: Bool
    let revision: Int
    let settings: DingConfig
    let versions: [Int]
    let legacy: [Legacy]
    let recent: [Item]
    let listeners: [String:String]
}
private struct DingCandidate: Decodable, Identifiable {
    let id, name: String
}

private let dingModes = ["off":"暂停", "observe":"只观察", "draft":"回复前都问我", "live":"按提示词决定"]
private let dingStates = ["investigating":"只读查证中", "demo_done":"演练完成", "auto":"准备直回", "pending":"待你确认", "sent":"平台已接受", "silent":"静默", "notice":"仅提醒", "unknown":"投递待核实",
    "expired":"已超时", "checking":"复核中", "cancelled":"已取消", "changed":"已失效", "answered":"本人已回",
    "paused":"暂停", "taken":"本人接管", "thinking":"判断中", "sending":"发送中", "interrupted":"处理已中断",
    "observe_ask":"观察 · 请示", "observe_notice":"观察 · 提醒", "observe_silent":"观察 · 静默", "observe_send":"观察 · 直回"]

@MainActor
struct DingInboxView: View {
    @EnvironmentObject private var model: DesktopModel
    @EnvironmentObject private var navigation: SettingsNavigation
    @State private var state: DingState?
    @State private var settings = DingConfig()
    @State private var section = 0
    @State private var notice = ""
    @State private var busy = false
    @State private var discard = false
    @State private var confirmSave = false
    @State private var searchKind = "group"
    @State private var parent = ""
    @State private var choosing = false
    @State private var query = ""
    @State private var manual = ""
    @State private var candidates: [DingCandidate] = []
    @State private var result = ""
    @State private var sample = ""
    @State private var testPrompt = ""
    @State private var trying = false

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            HStack {
                Text("钉钉消息托管").font(.system(size: 26,weight:.bold))
                Spacer()
                if busy { ProgressView().controlSize(.small) }
                Button("刷新") { Task { await load(refresh:true) } }
                Button("保存规则") { confirmSave = true }
                    .buttonStyle(.borderedProminent).disabled(state?.ready != true || state?.settings == settings)
            }
            Text("在机器人私聊引用通知，回复「不用回了」「就这么回」或「改成 明天确认」。多条待办请引用对应通知，或带编号回复。")
                .foregroundStyle(.secondary)
            if !notice.isEmpty { Text(notice).foregroundStyle(.orange).textSelection(.enabled) }
            if let state {
                if !state.ready {
                    Text("请先核对钉钉企业机器人、任务本人和个人订阅是否属于同一账号。").foregroundStyle(.orange)
                } else {
                    HStack {
                        if state.listeners["manager"] == "online" {
                            Label("托管服务在线",systemImage:"dot.radiowaves.left.and.right")
                        } else {
                            Label("接收服务离线，请检查 IM 服务",systemImage:"exclamationmark.triangle").foregroundStyle(.orange)
                        }
                        Spacer()
                        Toggle("暂停托管", isOn:$settings.paused).toggleStyle(.switch)
                    }
                    Picker("查看", selection:$section) {
                        Text("群聊与联系人").tag(0)
                        Text("默认规则").tag(1)
                        Text("处理记录").tag(2)
                    }.pickerStyle(.segmented).labelsHidden()
                    if section == 0 { rules(state) }
                    if section == 1 { defaults(state) }
                    if section == 2 { recent(state) }
                }
            }
        }
        .disabled(busy)
        .task {
            await load()
            while !Task.isCancelled {
                do { try await Task.sleep(nanoseconds: 8_000_000_000) } catch { return }
                guard !busy, let previous = state, settings == previous.settings else { continue }
                do {
                    let next:DingState = try await model.request("/ding-inbox",timeout:5)
                    guard !Task.isCancelled, !busy, state?.revision == previous.revision,
                          settings == previous.settings else { continue }
                    state = next
                    settings = next.settings
                    if notice == "托管状态刷新失败，请检查服务。" { notice = "" }
                } catch {
                    if !Task.isCancelled && !busy { notice = "托管状态刷新失败，请检查服务。" }
                }
            }
        }
        .onChange(of:settings) { value in navigation.hasUnsavedChanges = state?.settings != value }
        .onChange(of:navigation.requested) { value in if value != nil { discard = true } }
        .alert("放弃未保存的托管规则？",isPresented:$discard) {
            Button("继续编辑",role:.cancel) { navigation.cancelNavigation() }
            Button("放弃更改",role:.destructive) { navigation.finishNavigation() }
        }
        .alert("保存并应用托管规则？",isPresented:$confirmSave) {
            Button("取消",role:.cancel) {}
            Button("保存并应用") { Task { await load(save:true) } }
        } message: {
            Text("变更会使所有旧待确认稿失效。启用后，获准的消息将交给已配置的 SAM 模型处理，可能使用云服务。「按提示词决定」允许以本人身份直接发信。")
        }
        .sheet(isPresented:$choosing) { chooser }
        .sheet(isPresented:$trying) { trial }
    }

    @ViewBuilder private func rules(_ state: DingState) -> some View {
        HStack {
            Button("添加群聊") { choose("group") }
            Button("添加联系人") { choose("direct") }
            Spacer()
            Text("保存后生效").font(.caption).foregroundStyle(.secondary)
        }
        ForEach(state.legacy, id:\.target) { old in
            if !settings.rules.contains(where:{$0.target == old.target && $0.kind == "group"}) {
                HStack {
                    Text(old.name).bold()
                    Text("原有 @本人规则").foregroundStyle(.secondary)
                    Spacer()
                    Button("接入托管") { add(old.target, old.name, "group") }
                }
            }
        }
        Text("仅接管已添加的对象。只观察不会发通知或回信。移除原有群的托管规则会恢复旧 @本人行为，若要停止回复请选择暂停。")
            .font(.callout).foregroundStyle(.secondary)
        ForEach($settings.rules) { $rule in
            GroupBox {
                VStack(alignment:.leading,spacing:12) {
                    HStack {
                        Label(rule.name,systemImage:rule.kind=="group" ? "person.3" : "person")
                            .font(.headline)
                        Spacer()
                        mode($rule.mode)
                    }
                    Text(rule.target).textSelection(.enabled).font(.caption).foregroundStyle(.secondary)
                    if rule.kind=="group" {
                        Picker("接收范围",selection:$rule.trigger) {
                            Text("仅 @我").tag("at")
                            Text("群内消息").tag("all")
                        }.pickerStyle(.segmented)
                    }
                    if rule.mode != "off" && !settings.paused {
                        if rule.kind=="group" && rule.trigger=="at" {
                            Text("使用个人 @ 订阅，连接状态见接收服务。").font(.caption)
                        } else {
                            let status = state.listeners[rule.id] ?? ""
                            Text(["online":"已订阅","failed":"订阅失败，请检查账号后重新启用","connecting":"连接中"][status] ?? "待订阅或等待刷新")
                                .font(.caption).foregroundStyle(status=="online" ? Color.green : Color.orange)
                        }
                    }
                    editor("专属提示词 · 留空继承默认规则",$rule.prompt,settings.prompt)
                    if rule.kind=="group" {
                        Toggle("只判断下列成员的消息",isOn:$rule.only_members)
                        Text("成员提示词优先于群规则，留空继承。成员模式只能收紧群权限。").font(.caption).foregroundStyle(.secondary)
                        ForEach($rule.members,id:\.target) { $person in
                            Divider()
                            HStack {
                                Text(person.name).bold()
                                Spacer()
                                mode($person.mode)
                                Button("移除") { let id = person.target; rule.members.removeAll { $0.target == id } }
                            }
                            editor("成员专属提示词",$person.prompt,rule.prompt.isEmpty ? settings.prompt : rule.prompt)
                        }
                        Button("添加群内成员") { choose("direct",rule.id) }
                    }
                    HStack {
                        Spacer()
                        Button("移除托管规则",role:.destructive) { let id = rule.id; settings.rules.removeAll { $0.id == id } }
                    }
                }.padding(10).frame(maxWidth:.infinity,alignment:.leading)
            }
        }
    }

    private func mode(_ value: Binding<String>) -> some View {
        Picker("模式",selection:value) {
            ForEach(["off","observe","draft","live"],id:\.self) { Text(dingModes[$0] ?? "").tag($0) }
        }.labelsHidden().frame(width:155)
    }
    @ViewBuilder private func editor(_ title:String,_ value:Binding<String>,_ inherited:String) -> some View {
        HStack {
            Text(title).font(.callout)
            Spacer()
            Button("试跑") {
                testPrompt = value.wrappedValue.isEmpty ? inherited : value.wrappedValue
                sample = ""; result = ""; trying = true
            }
        }
        TextEditor(text:value).font(.body).padding(6).frame(minHeight:92)
            .overlay(RoundedRectangle(cornerRadius:6).stroke(.secondary.opacity(0.35)))
    }
    @ViewBuilder private func defaults(_ state:DingState) -> some View {
        editor("默认判断提示词",$settings.prompt,"")
        Text("写明哪些情况可以直回、需要先问你、只提醒或保持沉默。仅处理文本，无法执行外部操作。").foregroundStyle(.secondary)
        Text("在钉钉机器人私聊发送「托管测试」体验确认流程，不会对外发送。发送「待确认」查看未决项。30 分钟内有效。仅提醒和查证中不能直接发送，涉及执行操作时请另行核对授权。")
        Menu("载入历史版本 · 当前 v\(state.revision)") {
            ForEach(state.versions,id:\.self) { n in
                Button("v\(n)") { Task { await load(history:n) } }
            }
        }.fixedSize()
        Text("历史版本包含全部对象和权限。载入后需再次保存。").font(.caption)
    }
    @ViewBuilder private func recent(_ state:DingState) -> some View {
        if state.recent.isEmpty { Text("暂无处理记录。").foregroundStyle(.secondary) }
        ForEach(state.recent,id:\.code) { item in
            VStack(alignment:.leading,spacing:6) {
                HStack {
                    Text(item.title).bold()
                    Spacer()
                    Text(dingStates[item.state] ?? item.state).foregroundStyle(.secondary)
                }
                Text("\(item.code)-\(item.version) · " + Date(timeIntervalSince1970:item.created).formatted())
                    .font(.caption).textSelection(.enabled)
                if item.state == "investigating" {
                    Text("正在核对原消息与证据，超时将转给你处理。")
                } else if !item.reason.isEmpty { Text(item.reason) }
                if ["pending","investigating"].contains(item.state) {
                    Text("有效至 " + Date(timeIntervalSince1970:item.created + 1800).formatted(date:.omitted,time:.standard)).font(.caption)
                }
                if !item.draft.isEmpty { Text(item.draft).textSelection(.enabled).foregroundStyle(.secondary) }
                if item.notice=="unknown" { Text("通知未确认，请到钉钉机器人私聊发送「待确认」。").foregroundStyle(.orange) }
                Divider()
            }
        }
    }
    private func choose(_ kind:String,_ group:String = "") {
        searchKind = kind; parent = group; candidates = []; query = ""; manual = ""; result = ""; choosing = true
    }
    private func add(_ target:String,_ name:String,_ kind:String) {
        if !parent.isEmpty && choosing {
            if let i = settings.rules.firstIndex(where:{$0.id==parent}),
               !settings.rules[i].members.contains(where:{$0.target==target}) {
                settings.rules[i].members.append(DingPerson(target:target,name:name))
            }
        } else if !settings.rules.contains(where:{$0.kind==kind && $0.target==target}) {
            settings.rules.append(DingRule(target:target,name:name,kind:kind))
        }
        choosing = false
    }
    private var chooser: some View {
        VStack(alignment:.leading,spacing:14) {
            Text(searchKind=="group" ? "选择钉钉群" : "选择钉钉联系人").font(.title2.bold())
            HStack {
                TextField("群名或姓名",text:$query)
                Button("搜索") { Task { await search() } }.disabled(query.isEmpty || busy)
            }
            if !result.isEmpty { Text(result).foregroundStyle(.secondary) }
            ScrollView {
                ForEach(candidates) { candidate in
                    HStack {
                        VStack(alignment:.leading) { Text(candidate.name); Text(candidate.id).font(.caption).textSelection(.enabled) }
                        Spacer()
                        Button("选择") { add(candidate.id,candidate.name,searchKind) }
                    }
                }
            }.frame(height:190)
            HStack {
                TextField(searchKind=="group" ? "或填 openConversationId" : "或填 openDingTalkId",text:$manual)
                Button("按 ID 添加") { add(manual,query.isEmpty ? manual : query,searchKind) }.disabled(manual.isEmpty)
            }
            Button("取消") { choosing = false }.keyboardShortcut(.cancelAction)
        }.padding(24).frame(width:520)
    }
    private var trial: some View {
        VStack(alignment:.leading,spacing:14) {
            Text("模拟判断").font(.title2.bold())
            Text("仅将样例和提示词发送给已配置的 SAM 模型，不调用工具或发消息。")
            TextEditor(text:$sample).frame(height:90)
            Text(result).textSelection(.enabled)
            HStack {
                Button("关闭") { trying = false }.keyboardShortcut(.cancelAction)
                Spacer()
                Button("开始试跑") { Task { await preview() } }.disabled(busy || sample.isEmpty)
            }
        }.padding(24).frame(width:520)
    }
    private func search() async {
        busy = true; defer { busy = false }
        do {
            let q = query.addingPercentEncoding(withAllowedCharacters:.alphanumerics) ?? ""
            candidates = try await model.request("/ding-inbox/search?kind="+searchKind+"&query="+q,timeout:30)
            result = candidates.isEmpty ? "未找到匹配项，请核对名称或填写稳定 ID。" : "请核对同名对象的 ID。"
        } catch { result = error.localizedDescription }
    }
    private func preview() async {
        struct Decision: Decodable { let action, draft, reason:String }
        busy = true; defer { busy = false }
        do {
            let body = try JSONEncoder().encode(["prompt":testPrompt,"text":sample])
            let d:Decision = try await model.request("/ding-inbox/preview",method:"POST",body:body,timeout:60)
            result = [dingStates["observe_"+d.action] ?? d.action,d.reason,d.draft].joined(separator:"\n")
        } catch { result = error.localizedDescription }
    }
    private func load(save:Bool=false, history:Int?=nil, refresh:Bool=false) async {
        busy = true; defer { busy = false }
        do {
            let response:DingState
            if save {
                let data = try JSONEncoder().encode(DingEdit(revision:state?.revision ?? 0,settings:settings))
                response = try await model.request("/ding-inbox",method:"PUT",body:data)
            } else {
                response = try await model.request("/ding-inbox"+(history.map { "?revision=\($0)" } ?? ""))
            }
            if refresh && state != nil && settings != state?.settings {
                notice = "保留了尚未保存的修改。"
                return
            }
            if history == nil { state = response }
            settings = response.settings
            navigation.hasUnsavedChanges = settings != state?.settings
            notice = save ? "规则已保存，请稍后刷新查看订阅状态。" : ""
        } catch { notice = (error as? APIError)?.message ?? error.localizedDescription }
    }
}
