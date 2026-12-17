import SwiftUI
import UIKit

struct ContentView: View {
    @State private var serverURL: URL?
    @State private var errorMessage: String?
    @State private var shareItem: ShareItem?
    @State private var copied = false

    var body: some View {
        ZStack {
            Color(red: 0.043, green: 0.059, blue: 0.098).ignoresSafeArea()

            if let url = serverURL {
                ModWebView(url: url) { fileURL in
                    shareItem = ShareItem(url: fileURL)
                }
                .ignoresSafeArea(.container, edges: .bottom)
            } else if let err = errorMessage {
                VStack(spacing: 14) {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .font(.system(size: 38))
                        .foregroundColor(.red)
                    Text("Không thể khởi động ModSkinPorter")
                        .font(.headline)
                        .foregroundColor(.white)
                    ScrollView {
                        Text(err)
                            .font(.system(size: 11, design: .monospaced))
                            .foregroundColor(Color(red: 0.98, green: 0.72, blue: 0.72))
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .padding(12)
                    }
                    .background(Color.black.opacity(0.45))
                    .cornerRadius(10)
                    .frame(maxHeight: 340)
                    .padding(.horizontal, 16)

                    Button(action: {
                        UIPasteboard.general.string = err
                        copied = true
                    }) {
                        Text(copied ? "✔ Đã copy lỗi" : "Copy chi tiết lỗi")
                            .font(.subheadline.bold())
                            .padding(.horizontal, 18)
                            .padding(.vertical, 10)
                            .background(Color(red: 0.39, green: 0.40, blue: 0.95))
                            .foregroundColor(.white)
                            .cornerRadius(10)
                    }
                }
                .padding(.vertical, 24)
            } else {
                VStack(spacing: 16) {
                    ProgressView()
                        .progressViewStyle(CircularProgressViewStyle(tint: Color(red: 0.39, green: 0.40, blue: 0.95)))
                        .scaleEffect(1.4)
                    Text("AoV Mod Skin Porter")
                        .font(.title3.bold())
                        .foregroundColor(.white)
                    Text("Đang khởi chạy engine All Skin + Chống Trận Ảo...")
                        .font(.footnote)
                        .foregroundColor(.gray)
                }
            }
        }
        .preferredColorScheme(.dark)
        .sheet(item: $shareItem) { item in
            ShareSheet(items: [item.url])
        }
        .onAppear {
            guard serverURL == nil && errorMessage == nil else { return }
            PythonBridge.startServer { port, err in
                if let err = err {
                    errorMessage = err
                } else {
                    serverURL = URL(string: "http://127.0.0.1:\(port)")
                }
            }
        }
    }
}
