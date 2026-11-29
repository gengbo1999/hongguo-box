import XCTest
@testable import ShortDramaBox

/// 观看记录。上限、去重、删除三件事，错了就是「记录越滚越大」或「删不掉」。
final class WatchStoreTests: XCTestCase {

    private let prefix = "ut-\(UUID().uuidString.prefix(8))-"

    private func cleanup(_ store: WatchStore) {
        for s in store.items where s.seriesId.hasPrefix(prefix) {
            store.remove(seriesId: s.seriesId)
        }
    }

    func testRecordThenFind() {
        let store = WatchStore()
        let id = prefix + "one"
        store.record(seriesId: id, title: "测试剧", cover: "c", episode: 3, seconds: 12.5)
        XCTAssertTrue(store.items.contains { $0.seriesId == id }, "刚记的观看记录找不到")
        cleanup(store)
    }

    /// 同一部剧重复记录只能有一条（不然「继续观看」会列出十几个重复封面）
    func testSameSeriesDoesNotDuplicate() {
        let store = WatchStore()
        let id = prefix + "dup"
        store.record(seriesId: id, title: "测试剧", cover: "c", episode: 1, seconds: 1)
        store.record(seriesId: id, title: "测试剧", cover: "c", episode: 2, seconds: 2)
        store.record(seriesId: id, title: "测试剧", cover: "c", episode: 3, seconds: 3)
        XCTAssertEqual(store.items.filter { $0.seriesId == id }.count, 1, "同一部剧出现了多条记录")
        cleanup(store)
    }

    func testRemoveDeletesIt() {
        let store = WatchStore()
        let id = prefix + "del"
        store.record(seriesId: id, title: "测试剧", cover: "c", episode: 1, seconds: 1)
        store.remove(seriesId: id)
        XCTAssertFalse(store.items.contains { $0.seriesId == id }, "删了还在")
    }

    /// 上限：不能无限增长（用户记录几百部之后 App 会变卡）
    func testHistoryIsCapped() {
        let store = WatchStore()
        for i in 0..<130 {
            store.record(seriesId: prefix + "cap\(i)", title: "剧\(i)", cover: "c",
                         episode: 1, seconds: Double(i))
        }
        XCTAssertLessThanOrEqual(store.items.count, 100,
                                 "观看记录涨到了 \(store.items.count) 条，没有被截断")
        XCTAssertGreaterThan(store.items.count, 0)
        cleanup(store)
    }

    func testCleanupLeavesNoTestResidue() {
        let store = WatchStore()
        cleanup(store)
        XCTAssertFalse(store.items.contains { $0.seriesId.hasPrefix(prefix) },
                       "测试数据没清干净，会污染真实观看记录")
    }

    // MARK: - 推荐页续播
    //
    // 推荐流以前写死从第 1 集起播，记录里明明有进度却接不上。这里锁住选集的
    // 三条规则：有记录接记录、没记录回第 1 集、记录跟当前集列表对不上时也回第 1 集。

    private func eps(_ n: Int) -> [Episode] {
        (1...n).map { Episode(index: $0, vid: "v\($0)") }
    }

    private func record(_ id: String, episode: Int, seconds: Double = 30) -> WatchStore.Item {
        WatchStore.Item(seriesId: id, title: "测试剧", cover: "c",
                        episode: episode, seconds: seconds, updated: Date())
    }

    func testResumePicksRecordedEpisode() {
        let list = eps(5)
        let ep = FeedModel.resumeEpisode(in: list, record: record(prefix + "resume", episode: 4))
        XCTAssertEqual(ep.displayNumber, 4, "有观看记录却没从记录那集起播")
    }

    func testResumeFallsBackToFirstEpisodeWithoutRecord() {
        let ep = FeedModel.resumeEpisode(in: eps(5), record: nil)
        XCTAssertEqual(ep.index, 1, "第一次看应该从第 1 集起")
    }

    func testResumeIgnoresRecordOutsideEpisodes() {
        let ep = FeedModel.resumeEpisode(in: eps(3), record: record(prefix + "stale", episode: 99))
        XCTAssertEqual(ep.index, 1, "记录指向一集已经不在列表里，应该回第 1 集")
    }

    /// 多季拼接后播放列表里「第 1 集」会出现好几次，必须按「哪一季」匹配，
    /// 否则第 2 季第 1 集会命中第 1 季第 1 集。
    func testResumeMatchesSeasonWhenPlaylistIsMerged() {
        let list = [
            Episode(index: 1, vid: "s1e1", seriesId: "s1", seasonNumber: 1, episodeNumber: 1),
            Episode(index: 2, vid: "s1e2", seriesId: "s1", seasonNumber: 1, episodeNumber: 2),
            Episode(index: 3, vid: "s2e1", seriesId: "s2", seasonNumber: 2, episodeNumber: 1),
        ]
        let ep = FeedModel.resumeEpisode(in: list, record: record("s2", episode: 1))
        XCTAssertEqual(ep.vid, "s2e1", "多季剧续播串季了")
    }
}
