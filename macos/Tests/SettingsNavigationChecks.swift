import Foundation

@main struct SettingsNavigationChecks {
    @MainActor static func main() {
        let cyberNavigation = SettingsNavigation(isCyberSAM: true)
        cyberNavigation.open()
        precondition(cyberNavigation.page == .externalServices)

        let navigation = SettingsNavigation()
        precondition(!navigation.isPresented)
        navigation.open()
        precondition(navigation.page == .appearance)
        navigation.select(.permissions)
        navigation.permissionBusy = true
        navigation.select(.chat)
        precondition(navigation.page == .permissions && navigation.requested == nil)
        navigation.permissionBusy = false
        navigation.select(.service)
        precondition(navigation.page == .permissions && navigation.requested == .service)
        navigation.cancelNavigation()
        precondition(navigation.page == .permissions && navigation.requested == nil)
        navigation.select(.service)
        navigation.finishNavigation()
        precondition(navigation.page == .service && navigation.requested == nil)
        navigation.select(.chat)
        precondition(!navigation.isPresented)
        navigation.open()
        precondition(navigation.page == .service, "Reopening preserves the last settings category")
        navigation.select(.permissions)
        navigation.select(.chat)
        navigation.finishNavigation()
        precondition(!navigation.isPresented)
        // Toggle shortcut opens and closes settings, and guards unsaved edits on agents / documentWatch.
        navigation.toggle()
        precondition(navigation.isPresented && navigation.page == .permissions)
        navigation.finishNavigation()
        navigation.select(.agents)
        navigation.finishNavigation()
        precondition(navigation.page == .agents && !navigation.hasUnsavedChanges)
        navigation.select(.documentWatch)
        precondition(navigation.page == .documentWatch, "Clean agents page exits immediately")
        navigation.hasUnsavedChanges = true
        navigation.select(.chat)
        precondition(navigation.page == .documentWatch && navigation.requested == .chat, "Dirty documentWatch must guard exit")
        navigation.editingBusy = true
        navigation.select(.appearance)
        precondition(navigation.requested == .chat, "Busy editor blocks further navigation")
        navigation.editingBusy = false
        navigation.cancelNavigation()
        precondition(navigation.requested == nil && navigation.page == .documentWatch)
        navigation.toggle()
        precondition(navigation.requested == .chat)
        navigation.finishNavigation()
        precondition(!navigation.isPresented && !navigation.hasUnsavedChanges)
        navigation.open()
        navigation.select(.persona)
        precondition(navigation.page == .persona && navigation.page.title == "提示词与人格")
        precondition(!navigation.page.symbol.isEmpty)
        print("Settings navigation checks passed: inline routing, guarded exit (permissions/agents/documentWatch), toggle, busy state, last category")
    }
}
