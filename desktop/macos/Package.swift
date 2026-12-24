// swift-tools-version: 5.10
import PackageDescription

let package = Package(
    name: "MaterialCenterMac",
    platforms: [.macOS(.v14)],
    products: [.executable(name: "MaterialCenter", targets: ["MaterialCenter"])],
    targets: [.executableTarget(name: "MaterialCenter")]
)
