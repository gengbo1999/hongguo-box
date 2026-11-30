import XCTest
@testable import ShortDramaBox

/// 续播起点。用户反馈过两次「推荐页看了半段，点进去还是第 1 秒」，
/// 这条链路只能靠用例盯住：记录、推荐页带进来的位置、本页位置，
/// 谁优先、什么时候作废，写死在这里。
final class ResumePointTests: XCTestCase {

    private func rec(_ episode: Int, _ seconds: Double) -> WatchStore.Item {
        WatchStore.Item(seriesId: "s", title: "t", cover: "c",
                        episode: episode, seconds: seconds, updated: Date())
    }

    func testPagePositionWinsWhileSwiping() {
        XCTAssertEqual(
            ResumePoint.start(lastPosition: 42, previewAt: 8,
                              record: rec(1, 90), displayNumber: 1),
            42, "本页滑走再回来，应该接本页的位置")
    }

    func testPreviewPositionUsedWithoutRecord() {
        XCTAssertEqual(
            ResumePoint.start(lastPosition: 0, previewAt: 8.1,
                              record: nil, displayNumber: 1),
            8.1, "记录没落盘时，推荐页带进来的位置要能兜住")
    }

    func testRecordUsedForOtherEpisode() {
        XCTAssertEqual(
            ResumePoint.start(lastPosition: 0, previewAt: nil,
                              record: rec(5, 120), displayNumber: 5),
            120, "集号对得上才按记录续播")
    }

    func testRecordIgnoredForDifferentEpisode() {
        XCTAssertEqual(
            ResumePoint.start(lastPosition: 0, previewAt: nil,
                              record: rec(5, 120), displayNumber: 1),
            0, "记录是第 5 集的，第 1 集不能拿它跳")
    }

    func testFurthestWinsBetweenPreviewAndRecord() {
        XCTAssertEqual(
            ResumePoint.start(lastPosition: 0, previewAt: 8,
                              record: rec(1, 97), displayNumber: 1),
            97, "预览的 seek 没落地时，不能把记录里的位置丢掉")
        XCTAssertEqual(
            ResumePoint.start(lastPosition: 0, previewAt: 20,
                              record: rec(1, 97), displayNumber: 1),
            97, "记录更靠后就用记录")
        XCTAssertEqual(
            ResumePoint.start(lastPosition: 0, previewAt: 120,
                              record: rec(1, 97), displayNumber: 1),
            120, "预览更靠后就用预览")
    }

    func testShortPositionsAreIgnored() {
        XCTAssertEqual(
            ResumePoint.start(lastPosition: 2, previewAt: 1.5,
                              record: rec(1, 2), displayNumber: 1),
            0, "不到 3 秒当作没看过，别让片头反复跳")
    }

    func testInvalidNumbersAreIgnored() {
        XCTAssertEqual(
            ResumePoint.start(lastPosition: .nan, previewAt: .infinity,
                              record: rec(1, .nan), displayNumber: 1),
            0, "脏数据不能把起播位置带飞")
    }
}