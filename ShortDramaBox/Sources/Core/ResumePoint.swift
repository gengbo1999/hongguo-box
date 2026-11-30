import AVFoundation

/// 起播位置该定在哪一秒。
///
/// 抽成纯函数是为了能单测：用户反馈过两次「推荐页看了半段，点进去还是第 1 秒」，
/// 这种事只能靠用例盯住，不能靠人肉点。
enum ResumePoint {
    /// 小于这个秒数当作「没看过」。片头本来就要看一眼，
    /// 而记录里 1、2 秒的噪声反而会让人以为续播没生效。
    static let minimum: Double = 3

    /// 优先级：本页上次播到的位置 → 推荐页带进来的位置 / 观看记录（取靠后的）→ 0。
    ///
    /// - `lastPosition`：播放页自己滑走再滑回来，本页位置最准。
    /// - `previewAt`：推荐页点画面那一瞬间卡片的位置，不依赖记录落盘。
    /// - `record`：退出重进只能靠它，集号要对得上才算数。
    ///
    /// 为什么 `previewAt` 和记录取 max：预览的 seek 万一没落地，卡片可能正从
    /// 第 0 秒放着，此时记录里的位置才是用户真正看到过的地方；反过来记录被冲掉时
    /// 只能靠 `previewAt`。取靠后的那个，两种情况都不会「退回到第一秒」。
    static func start(lastPosition: Double,
                      previewAt: Double?,
                      record: WatchStore.Item?,
                      displayNumber: Int) -> Double {
        if lastPosition.isFinite, lastPosition > minimum { return lastPosition }
        let recorded: Double? = {
            guard let record, record.episode == displayNumber,
                  record.seconds.isFinite, record.seconds > minimum else { return nil }
            return record.seconds
        }()
        if let previewAt, previewAt.isFinite, previewAt > minimum {
            return max(previewAt, recorded ?? 0)
        }
        return recorded ?? 0
    }
}

/// 给新起的 `AVPlayer` 做续播 seek。
///
/// 直接 `seek` 有两个坑：item 还没 `readyToPlay` 时这次 seek 会被丢掉；
/// 目标超过时长时会停在奇怪的位置。所以这里等就绪、夹到时长内、回读落点，
/// 没到位再补一次 —— 不然用户看到的就是「明明有记录，还是从第 1 秒开始」。
enum PlayerSeek {
    /// 等 item 就绪的上限
    static let readyTimeout: TimeInterval = 6
    /// 落点误差超过这个就算没到位
    static let tolerance: Double = 1.5

    @discardableResult
    static func to(_ seconds: Double, in player: AVPlayer) async -> Bool {
        guard seconds.isFinite, seconds > 0 else { return false }

        let deadline = Date().addingTimeInterval(readyTimeout)
        while player.currentItem?.status != .readyToPlay, Date() < deadline {
            if Task.isCancelled { return false }
            try? await Task.sleep(nanoseconds: 50_000_000)
        }

        // 记录可能来自更长的另一集（换源/多季），别跳到时长外面去
        var target = seconds
        let duration = player.currentItem?.duration.seconds ?? .nan
        if duration.isFinite, duration > 0, target > duration - 1 {
            target = max(0, duration - 1)
        }
        let time = CMTime(seconds: target, preferredTimescale: 600)

        for attempt in 1...3 {
            if Task.isCancelled { return false }
            let accepted = await player.seek(to: time,
                                             toleranceBefore: .zero,
                                             toleranceAfter: .zero)
            let landed = player.currentTime().seconds
            if accepted, landed.isFinite, abs(landed - target) <= tolerance { return true }
            HGLog.w("续播", "seek 第\(attempt)次没到位：目标 \(Int(target))s"
                    + " 实际 \(landed.isFinite ? String(format: "%.2f", landed) : "未知")s")
            try? await Task.sleep(nanoseconds: 80_000_000)
        }
        return false
    }
}