import SwiftUI
import UIKit
import WebKit

struct ModWebView: UIViewRepresentable {
    let url: URL
    let onShareFile: (URL) -> Void

    func makeCoordinator() -> Coordinator {
        Coordinator(onShareFile: onShareFile)
    }

    func makeUIView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        let contentController = WKUserContentController()
        contentController.add(context.coordinator, name: "iosShare")
        contentController.add(context.coordinator, name: "iosOpenFiles")
        config.userContentController = contentController
        config.allowsInlineMediaPlayback = true

        let webView = WKWebView(frame: .zero, configuration: config)
        webView.isOpaque = false
        webView.backgroundColor = UIColor(red: 0.039, green: 0.043, blue: 0.059, alpha: 1.0)
        webView.scrollView.backgroundColor = webView.backgroundColor
        webView.scrollView.contentInsetAdjustmentBehavior = .never
        webView.scrollView.bounces = false
        webView.scrollView.alwaysBounceVertical = false
        webView.load(URLRequest(url: url))
        return webView
    }

    func updateUIView(_ uiView: WKWebView, context: Context) {}

    final class Coordinator: NSObject, WKScriptMessageHandler {
        let onShareFile: (URL) -> Void

        init(onShareFile: @escaping (URL) -> Void) {
            self.onShareFile = onShareFile
        }

        func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
            if message.name == "iosOpenFiles" {
                PythonBridge.ensureWorkspaceNow()
                let docsPath = PythonBridge.documentsRootPath()
                let encoded = docsPath.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? docsPath
                let targetURL = URL(string: "shareddocuments://\(encoded)") ?? URL(string: "shareddocuments://")
                if let url = targetURL {
                    DispatchQueue.main.async {
                        UIApplication.shared.open(url, options: [:], completionHandler: nil)
                    }
                }
                return
            }
            guard message.name == "iosShare",
                  let dict = message.body as? [String: Any],
                  let path = dict["path"] as? String else { return }
            let fileURL = URL(fileURLWithPath: path)
            guard FileManager.default.fileExists(atPath: fileURL.path) else { return }
            DispatchQueue.main.async {
                self.onShareFile(fileURL)
            }
        }
    }
}

struct ShareSheet: UIViewControllerRepresentable {
    let items: [Any]

    func makeUIViewController(context: Context) -> UIActivityViewController {
        UIActivityViewController(activityItems: items, applicationActivities: nil)
    }

    func updateUIViewController(_ uiViewController: UIActivityViewController, context: Context) {}
}

struct ShareItem: Identifiable {
    let id = UUID()
    let url: URL
}
