// Frames and narration to an MP4, with the encoder macOS ships: swift encode.swift <frames dir> <fps> <audio.m4a> <out.mp4>
import AVFoundation
import CoreGraphics
import Foundation
import ImageIO

let args = CommandLine.arguments
guard args.count == 5, let fps = Int32(args[2]) else { fatalError("usage: encode.swift <frames dir> <fps> <audio> <out.mp4>") }
let frames = try FileManager.default.contentsOfDirectory(atPath: args[1]).filter { $0.hasSuffix(".jpg") }.sorted()
let (width, height) = (1920, 1080)
let silent = URL(fileURLWithPath: NSTemporaryDirectory()).appendingPathComponent("explainer-\(getpid()).mp4")
let out = URL(fileURLWithPath: args[4])
try? FileManager.default.removeItem(at: out)

func wait(_ start: (@escaping () -> Void) -> Void) {
    let done = DispatchSemaphore(value: 0)
    start { done.signal() }
    done.wait()
}

// 1. the picture
let writer = try AVAssetWriter(outputURL: silent, fileType: .mp4)
let input = AVAssetWriterInput(mediaType: .video, outputSettings: [
    AVVideoCodecKey: AVVideoCodecType.h264, AVVideoWidthKey: width, AVVideoHeightKey: height,
    AVVideoCompressionPropertiesKey: [AVVideoAverageBitRateKey: 5_000_000, AVVideoProfileLevelKey: AVVideoProfileLevelH264HighAutoLevel],
])
let pixels = AVAssetWriterInputPixelBufferAdaptor(assetWriterInput: input, sourcePixelBufferAttributes: [
    kCVPixelBufferPixelFormatTypeKey as String: kCVPixelFormatType_32BGRA, kCVPixelBufferWidthKey as String: width, kCVPixelBufferHeightKey as String: height,
])
writer.add(input)
guard writer.startWriting() else { fatalError("\(writer.error!)") }
writer.startSession(atSourceTime: .zero)
for (i, name) in frames.enumerated() {
    guard let src = CGImageSourceCreateWithURL(URL(fileURLWithPath: args[1] + "/" + name) as CFURL, nil),
          let image = CGImageSourceCreateImageAtIndex(src, 0, nil) else { fatalError("unreadable frame \(name)") }
    var buffer: CVPixelBuffer?
    CVPixelBufferPoolCreatePixelBuffer(nil, pixels.pixelBufferPool!, &buffer)
    CVPixelBufferLockBaseAddress(buffer!, [])
    let ctx = CGContext(data: CVPixelBufferGetBaseAddress(buffer!), width: width, height: height, bitsPerComponent: 8,
                        bytesPerRow: CVPixelBufferGetBytesPerRow(buffer!), space: CGColorSpace(name: CGColorSpace.sRGB)!,
                        bitmapInfo: CGImageAlphaInfo.premultipliedFirst.rawValue | CGBitmapInfo.byteOrder32Little.rawValue)!
    ctx.draw(image, in: CGRect(x: 0, y: 0, width: width, height: height))
    CVPixelBufferUnlockBaseAddress(buffer!, [])
    while !input.isReadyForMoreMediaData { usleep(2000) }
    guard pixels.append(buffer!, withPresentationTime: CMTime(value: CMTimeValue(i), timescale: fps)) else { fatalError("\(writer.error!)") }
}
input.markAsFinished()
wait { writer.finishWriting(completionHandler: $0) }

// 2. the picture and the narration together, neither encoded again
let movie = AVMutableComposition()
for (url, kind) in [(silent, AVMediaType.video), (URL(fileURLWithPath: args[3]), AVMediaType.audio)] {
    let asset = AVURLAsset(url: url)
    guard let from = asset.tracks(withMediaType: kind).first else { fatalError("no \(kind.rawValue) track in \(url.path)") }
    let to = movie.addMutableTrack(withMediaType: kind, preferredTrackID: kCMPersistentTrackID_Invalid)!
    try to.insertTimeRange(CMTimeRange(start: .zero, duration: asset.duration), of: from, at: .zero)
}
let export = AVAssetExportSession(asset: movie, presetName: AVAssetExportPresetPassthrough)!
export.outputURL = out
export.outputFileType = .mp4
export.shouldOptimizeForNetworkUse = true
wait { export.exportAsynchronously(completionHandler: $0) }
try? FileManager.default.removeItem(at: silent)
guard export.status == .completed else { fatalError("\(String(describing: export.error))") }
print("\(frames.count) frames -> \(out.path)")
