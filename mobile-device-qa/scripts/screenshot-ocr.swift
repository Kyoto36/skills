import Foundation
import Vision

let arguments = Array(CommandLine.arguments.dropFirst())
guard (1...2).contains(arguments.count),
      FileManager.default.isReadableFile(atPath: arguments[0]) else {
    FileHandle.standardError.write(Data("Usage: swift screenshot-ocr.swift IMAGE [BCP-47-LANGUAGE]\n".utf8))
    exit(2)
}

let request = VNRecognizeTextRequest()
request.recognitionLevel = .accurate
if arguments.count == 2 {
    request.recognitionLanguages = [arguments[1]]
}

do {
    let handler = VNImageRequestHandler(url: URL(fileURLWithPath: arguments[0]))
    try handler.perform([request])
    let rows = (request.results ?? []).sorted { left, right in
        if abs(left.boundingBox.midY - right.boundingBox.midY) < 0.015 {
            return left.boundingBox.minX < right.boundingBox.minX
        }
        return left.boundingBox.midY > right.boundingBox.midY
    }
    for row in rows {
        guard let text = row.topCandidates(1).first?.string else { continue }
        let bounds = row.boundingBox
        let coordinates = String(format: "%.4f\t%.4f\t%.4f\t%.4f",
                                 bounds.minX, 1 - bounds.maxY, bounds.width, bounds.height)
        print("\(coordinates)\t\(text)")
    }
} catch {
    FileHandle.standardError.write(Data("OCR failed. Check the image format and recognition language.\n".utf8))
    exit(1)
}
