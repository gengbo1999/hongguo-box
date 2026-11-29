import Foundation
import SwiftUI

/// 观看进度 / 历史（本地持久化）
final class WatchStore: ObservableObject {
    static let shared = WatchStore()
    struct Item: Codable, Identifiable {
        var id: String { seriesId }
        let seriesId: String
        var title: String
        var cover: String
        var episode: Int
        var seconds: Double
        var updated: Date
    }
    @Published private(set) var items: [Item] = []
    private let key = "watch_history"

    init() { load() }
    private func load() {
        guard let d = UserDefaults.standard.data(forKey: key),
              let v = try? JSONDecoder().decode([Item].self, from: d) else { return }
        items = v.sorted { $0.updated > $1.updated }
    }
    private func save() {
        if let d = try? JSONEncoder().encode(items) { UserDefaults.standard.set(d, forKey: key) }
    }
    func progress(seriesId: String) -> Item? { items.first { $0.seriesId == seriesId } }
    func record(seriesId: String, title: String, cover: String, episode: Int, seconds: Double) {
        var list = items.filter { $0.seriesId != seriesId }
        list.insert(Item(seriesId: seriesId, title: title, cover: cover,
                         episode: episode, seconds: seconds, updated: Date()), at: 0)
        items = Array(list.prefix(100)); save()
    }
    func remove(seriesId: String) {
        items.removeAll { $0.seriesId == seriesId }; save()
    }
    func clear() { items = []; save() }
}

/// 浅色主题：按红果短剧的取色来，不是纯白底。
///
/// 取色依据（红果官方 H5 7.4.7.32 的样式表与 App 弹窗实测）：
/// 页面底色是冷调浅灰（CSS 主色阶 #f1f1f5 / #fafafc，弹窗浅面 #F3F3F3），
/// 卡片白色 #FFFFFF，正文近黑 #131414，次要文字 #9C9CA7，
/// 主色是橙 #FF7F0F（下载按钮/图标描边实测 #FF7F0F–#FF8E2B）。
///
/// 只服务「内容页」（首页/分类/搜索/记录/详情）。推荐流仍是整屏视频（深色卡片）；
/// 播放页跟随这套浅色（选集面板白底），视频四周的留白由 PlayerBackdrop 的模糊底补。
enum HGTheme {
    /// 页面底色（不是纯白，红果用的是浅灰）
    static let bg = Color(red: 0.957, green: 0.957, blue: 0.969)
    /// 卡片
    static let card = Color.white
    /// 输入框 / 未选中格子 / 浅灰填充
    static let fill = Color(red: 0.925, green: 0.925, blue: 0.941)
    /// 封面占位
    static let cover = Color(red: 0.910, green: 0.910, blue: 0.929)
    /// 分割线
    static let divider = Color(red: 0.902, green: 0.902, blue: 0.910)
    /// 正文
    static let text = Color(red: 0.075, green: 0.078, blue: 0.078)
    /// 次要文字
    static let sub = Color(red: 0.612, green: 0.612, blue: 0.655)
    /// 主色（红果的橙）
    static let accent = Color(red: 1.0, green: 0.498, blue: 0.059)
    /// 主色淡底
    static let accentSoft = Color(red: 1.0, green: 0.498, blue: 0.059).opacity(0.12)
    /// 选中态（选集里「正在看」的那一集）
    static let selected = accentSoft
    /// 主按钮渐变（红果的 CTA 是橙渐变）
    static let accentGradient = LinearGradient(
        colors: [Color(red: 1.0, green: 0.647, blue: 0.212),
                 Color(red: 1.0, green: 0.400, blue: 0.000)],
        startPoint: .topLeading, endPoint: .bottomTrailing)
}

struct PosterCard: View {
    let series: Series
    var width: CGFloat = 120
    var progressText: String? = nil

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            ZStack(alignment: .bottomLeading) {
                AsyncImage(url: URL(string: series.cover)) { phase in
                    switch phase {
                    case .success(let img): img.resizable().aspectRatio(contentMode: .fill)
                    default: Rectangle().fill(HGTheme.cover)
                        .overlay(Image(systemName: "photo").foregroundStyle(.secondary))
                    }
                }
                .frame(width: width, height: width * 4 / 3)
                .clipShape(RoundedRectangle(cornerRadius: 10))
                .overlay(alignment: .topLeading) {
                    SourceBadge(series: series).padding(5)
                }
                if let t = progressText ?? (series.rightText.isEmpty ? nil : series.rightText) {
                    Text(t).font(.system(size: 10, weight: .semibold))
                        .padding(.horizontal, 5).padding(.vertical, 2)
                        .background(.black.opacity(0.6)).foregroundStyle(.white)
                        .clipShape(RoundedRectangle(cornerRadius: 5))
                        .padding(5)
                }
            }
            Text(series.title).font(.system(size: 12)).lineLimit(2)
                .foregroundStyle(.primary)
                // 固定两行高度，同一行卡片标题长短不一时也能对齐
                .frame(width: width, height: 31, alignment: .topLeading)
            HStack(spacing: 4) {
                if series.episodeCount > 0 {
                    Text("全\(series.episodeCount)集")
                }
                if (series.sources?.count ?? 0) > 1 || series.alternates?.isEmpty == false {
                    Text("可换源")
                        .foregroundStyle(Color(red: 0.10, green: 0.78, blue: 0.85).opacity(0.9))
                }
            }
            .font(.system(size: 10))
            .foregroundStyle(.secondary)
            .frame(width: width, height: 12, alignment: .leading)
        }
    }
}



// MARK: - 来源标记

extension Series {
    /// 归一化来源：老数据没有 source 字段，按 id 前缀兜底。
    var sourceKind: String {
        if !source.isEmpty { return source }
        if id.hasPrefix("dy:") { return "dy" }
        return "hg"
    }

    var sourceName: String {
        switch sourceKind {
        case "dy": return "抖音"
        default: return "红果"
        }
    }

    var sourceSymbol: String {
        switch sourceKind {
        case "dy": return "music.note"
        default: return "play.rectangle.fill"
        }
    }

    var sourceTint: Color {
        switch sourceKind {
        case "dy": return Color(red: 0.10, green: 0.78, blue: 0.85)
        default: return Color(red: 0.95, green: 0.35, blue: 0.25)
        }
    }
}

/// 播放页视频四周的底色：封面放大 → 模糊 → 压暗。
///
/// 片库里一半以上是横屏 1920x1080，竖屏手机上按「适应」显示时上下必然留两条。
/// 这两条留白用纯黑，整页看起来就像一块黑板（用户直接问「红果里面是黑色吗」）。
/// 红果的做法是拿画面本身的色调垫底：这里用剧封面做同样的模糊底，
/// 竖屏片源铺满时它被完全盖住，不影响观感。
struct PlayerBackdrop: View {
    let cover: String

    var body: some View {
        GeometryReader { geo in
            AsyncImage(url: URL(string: cover)) { phase in
                if let img = phase.image {
                    img.resizable()
                        .aspectRatio(contentMode: .fill)
                        .frame(width: geo.size.width, height: geo.size.height)
                        .clipped()
                } else {
                    Color.black
                }
            }
        }
        .scaleEffect(1.2)          // 模糊会让边缘变透明，放大一点别露出黑边
        .saturation(1.5)           // 多数剧封面本身偏暗，提一点色相才不像黑底
        .blur(radius: 40, opaque: true)
        .overlay(Color.black.opacity(0.42))
        .clipped()
        .ignoresSafeArea()
    }
}

/// 封面/详情用的小标签：图标 + 文字，一眼区分红果 / 抖音。
struct SourceBadge: View {
    let series: Series
    var fontSize: CGFloat = 9

    var body: some View {
        HStack(spacing: 2) {
            Image(systemName: series.sourceSymbol)
                .font(.system(size: fontSize - 1, weight: .bold))
            Text(series.sourceName)
                .font(.system(size: fontSize, weight: .semibold))
        }
        .foregroundStyle(.white)
        .padding(.horizontal, 5).padding(.vertical, 2)
        .background(series.sourceTint.opacity(0.92))
        .clipShape(Capsule())
    }
}

/// 选集档位缓存 + 批量预取。
///
/// 官方批量接口 `mixed_video_id_map` 一次能取 5 个 vid 的档位。
/// 播放页拿它把后面几集的地址提前取好，滑到下一集就不用再等一次
/// 「获取播放地址…」；顺手把下一集的片子也预下载解密好，切集直接开播。
final class TrackCache: @unchecked Sendable {
    static let shared = TrackCache()
    private let lock = NSLock()
    /// 缓存上限：一集档位约 1KB，60 集也就几十 KB，不会成为内存负担
    private let cap = 60
    private var store: [String: [VideoTrack]] = [:]
    private var order: [String] = []
    /// 已经试过但没拿到的 vid：别反复打接口
    private var tried: Set<String> = []
    private var inFlight: Set<String> = []

    func cached(_ vid: String) -> [VideoTrack]? {
        lock.lock(); defer { lock.unlock() }
        return store[vid]
    }

    func put(_ vid: String, _ list: [VideoTrack]) {
        lock.lock(); defer { lock.unlock() }
        tried.insert(vid)
        guard !list.isEmpty else { return }
        if store[vid] == nil { order.append(vid) }
        store[vid] = list
        while order.count > cap, let first = order.first {
            order.removeFirst(); store[first] = nil
        }
    }
    /// 批量预取（内部按 5 个一组切分请求）。已缓存/在飞/试过的不重复发。
    func prefetch(_ vids: [String]) {
        lock.lock()
        let want = vids.filter { store[$0] == nil && !inFlight.contains($0) && !tried.contains($0) }
        for v in want { inFlight.insert(v) }
        lock.unlock()
        guard !want.isEmpty else { return }
        Task {
            let got = await PlayerAPI.multiTracks(for: want)
            lock.lock()
            for v in want {
                inFlight.remove(v)
                if let list = got[v], !list.isEmpty {
                    if store[v] == nil { order.append(v) }
                    store[v] = list
                    while order.count > cap, let first = order.first {
                        order.removeFirst(); store[first] = nil
                    }
                } else {
                    tried.insert(v)
                }
            }
            lock.unlock()
        }
    }
    /// 换剧时清掉上一部的缓存，免得越积越多
    func clear() {
        lock.lock(); defer { lock.unlock() }
        store.removeAll(); order.removeAll(); tried.removeAll()
    }
}

/// 全局播放权：任何时刻只允许一个画面在播、只允许一路声音。
///
/// 推荐页的卡片在 fullScreenCover / sheet 后面不会被自动暂停 ——
/// 弹出播放页之后两个 AVPlayer 一起响，就是「两个视频同时播放、声音重叠」。
/// 视图层已经按「有没有弹层」把底色停掉，这里再加一道硬保证：
/// 谁最后申请播放权，谁就把上一个持有者停掉。
///
/// 注意不要标 @MainActor：调用点在 View 的普通方法里，
/// iOS 上那是同步的非隔离上下文，标了隔离直接编译不过
/// （error: call to main actor-isolated instance method in a
///  synchronous nonisolated context）。改用锁保护，
/// 并把「停上一个」确保派回主线程执行。
final class PlaybackCenter: @unchecked Sendable {
    static let shared = PlaybackCenter()
    private let lock = NSLock()
    private var owner: String?
    private var stop: (() -> Void)?

    /// 申请播放权。上一个持有者会被立刻停掉。
    func claim(_ id: String, stop: @escaping () -> Void) {
        lock.lock()
        // 自己重复申请就别把自己停了
        let prev: (() -> Void)? = (owner == id) ? nil : self.stop
        owner = id
        self.stop = stop
        lock.unlock()
        if let prev { onMain(prev) }
    }

    /// 归还。只有自己还持有时才清空，免得把后来者的播放权一起抹掉。
    func release(_ id: String) {
        lock.lock()
        if owner == id { owner = nil; stop = nil }
        lock.unlock()
    }

    /// 停播放器得在主线程做。本来就在主线程就直接同步执行，
    /// 这样「先停上一个、再播下一个」的顺序是确定的。
    private func onMain(_ f: @escaping () -> Void) {
        if Thread.isMainThread { f() } else { DispatchQueue.main.async(execute: f) }
    }
}
