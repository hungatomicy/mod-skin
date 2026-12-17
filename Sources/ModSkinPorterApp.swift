import SwiftUI

@main
struct ModSkinPorterApp: App {
    init() {
        // Create Documents/{res goc, res mod, output, source, SkinLibrary} immediately on launch
        // so Apple Files (Tệp -> Trên iPhone của tôi -> ModSkinPorter) shows them right away.
        PythonBridge.ensureWorkspaceNow()
    }

    var body: some Scene {
        WindowGroup {
            ContentView()
        }
    }
}
