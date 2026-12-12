// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "LooperKit",
    platforms: [
        .iOS(.v17),
        .macOS(.v14),
    ],
    products: [
        .library(
            name: "LooperKit",
            targets: ["LooperKit"]
        ),
    ],
    targets: [
        .target(
            name: "LooperKit",
            swiftSettings: [
                .enableUpcomingFeature("ExistentialAny"),
            ]
        ),
        .testTarget(
            name: "LooperKitTests",
            dependencies: ["LooperKit"]
        ),
    ]
)
