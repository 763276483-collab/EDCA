//! Small fixed phrase checks that must work instantly and without asking a model.
//! Derived from SayHand commit 7e628357a21cf06a6713ba03131ba428dfce9b7b (MIT).

fn clean(s: &str) -> String {
    s.chars()
        .filter(|c| c.is_alphanumeric())
        .flat_map(char::to_lowercase)
        .collect()
}

/// In English a phrase counts as whole words only: "no" is not in "now".
fn words(s: &str) -> Vec<String> {
    s.split_whitespace().map(clean).collect()
}

/// The whole utterance is a plain yes. Anything longer or mixed does not count.
pub fn is_confirm(utterance: &str) -> bool {
    let c = clean(utterance);
    if matches!(
        c.strip_prefix("yes").or_else(|| c.strip_prefix("ok")).unwrap_or(&c),
        "confirm" | "confirmed" | "iconfirm" | "confirmit"
    ) {
        return true;
    }
    let c = c.trim_start_matches(['嗯', '好', '对', '我', '是', '的']);
    c.strip_prefix("确认").is_some_and(|r| {
        matches!(
            r,
            "" | "确认"
                | "吧"
                | "了"
                | "好了"
                | "可以"
                | "没问题"
                | "发送"
                | "发吧"
                | "发"
                | "删除"
                | "删吧"
                | "提交"
                | "执行"
                | "操作"
        )
    })
}

pub fn is_refusal(utterance: &str) -> bool {
    let c = clean(utterance);
    [
        "不确认", "别", "不要", "不用", "取消", "算了", "不行", "先不", "不发", "不删", "停",
    ]
    .iter()
    .any(|p| c.contains(p))
        || words(utterance)
            .iter()
            .any(|w| ["no", "nope", "not", "dont", "cancel", "stop"].contains(&w.as_str()))
}

/// The whole utterance only says stop.
pub fn is_stop(utterance: &str) -> bool {
    let c = clean(utterance);
    let c = c.trim_end_matches(['吧', '啊', '了']);
    matches!(
        c,
        "停" | "停停"
            | "停下"
            | "停下来"
            | "停止"
            | "停一下"
            | "别动"
            | "取消"
            | "快停"
            | "住手"
            | "先停"
            | "先停一下"
            | "stop"
            | "stopit"
            | "stopthat"
            | "stopnow"
            | "pleasestop"
            | "stopplease"
            | "stopstop"
            | "cancel"
            | "cancelthat"
    )
}

/// The last sentence or clause of it only says stop (supports Chinese comma/period pauses like "向下滚两屏，停").
pub fn ends_in_stop(words: &str) -> bool {
    let end = |c: char| "。！？.!?，,\n".contains(c);
    is_stop(
        words
            .trim_end()
            .trim_end_matches(end)
            .rsplit(end)
            .next()
            .unwrap_or(""),
    )
}

/// The whole utterance only says the task is over.
pub fn is_finished(utterance: &str) -> bool {
    let c = clean(utterance);
    matches!(
        c.as_str(),
        "好了"
            | "可以了"
            | "行了"
            | "就这样"
            | "就这样吧"
            | "没事了"
            | "谢谢"
            | "好了谢谢"
            | "可以了谢谢"
            | "搞定"
            | "thanks"
            | "thankyou"
            | "okthanks"
            | "okthankyou"
            | "thatsall"
            | "thatsit"
    )
}

/// Only the tail of a sentence, a sound or punctuation.
pub fn is_tail(words: &str) -> bool {
    words
        .chars()
        .filter(|c| c.is_alphanumeric())
        .all(|c| "吧了啊呢哦嗯呀嘛啦哈呃额".contains(c))
}

const CUES: [&str; 15] = [
    "不对", "不是", "错了", "算了", "等等", "等一下", "等下", "先别", "别点", "别动", "停一下",
    "停下", "取消", "不要", "说错",
];

/// Did the newest `added` bytes of `heard` complete a phrase that may turn the request around?
pub fn turned_around(heard: &str, added: usize) -> bool {
    let old = heard.len().saturating_sub(added);
    CUES.iter()
        .any(|c| heard.rfind(c).is_some_and(|p| p + c.len() > old))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn confirm_is_strict() {
        for s in ["确认", "确认。", "嗯，确认", "我确认", "确认，确认", "好的，确认发送。"] {
            assert!(is_confirm(s), "{s}");
        }
        for s in [
            "不确认",
            "先别确认",
            "确认一下地址对不对",
            "你确认过了吗",
            "他说要确认",
            "好的",
            "",
            "确认不了",
        ] {
            assert!(!is_confirm(s), "{s}");
        }
        for s in ["Confirm.", "Yes, confirm", "OK, confirm it.", "Confirmed"] {
            assert!(is_confirm(s), "{s}");
        }
        for s in ["Confirm the address first", "yes", "ok", "Don't confirm", "Did you confirm?"] {
            assert!(!is_confirm(s), "{s}");
        }
        assert!(
            is_refusal("No.")
                && is_refusal("Don't send it")
                && is_refusal("cancel that")
                && !is_refusal("Send it now")
                && !is_refusal("Confirm")
        );
        assert!(is_refusal("不确认") && is_refusal("算了吧") && !is_refusal("确认"));
    }

    #[test]
    fn stop_and_finish_need_the_whole_utterance() {
        assert!(
            is_stop("停！")
                && is_stop("停下来吧。")
                && !is_stop("停车场在哪")
                && !is_stop("把音乐停了再打开")
        );
        assert!(
            ends_in_stop("停。")
                && ends_in_stop("打开记事本。停下！")
                && ends_in_stop("向下滚两屏，停")
                && ends_in_stop("算出来。\n停")
                && ends_in_stop("Open the mail. Stop!")
        );
        assert!(
            !ends_in_stop("")
                && !ends_in_stop("停。打开记事本。")
                && !ends_in_stop("把音乐停一下。")
        );
        assert!(
            is_stop("Stop!")
                && is_stop("Stop it.")
                && !is_stop("Stop the music")
                && is_finished("Thanks.")
                && is_finished("That's all")
                && !is_finished("Thanks, now open the mail")
        );
        assert!(is_finished("好了，谢谢。") && !is_finished("好了然后打开计算器"));
    }

    #[test]
    fn the_tail_of_a_sentence_says_nothing_new() {
        assert!(is_tail("") && is_tail(" ") && is_tail("。") && is_tail("吧。") && is_tail("了啊"));
        assert!(!is_tail("别") && !is_tail("吧，再打开") && !is_tail("ok"));
    }

    #[test]
    fn corrections_fire_once() {
        let h = "打开记事本，哦不对";
        assert!(turned_around(h, "对".len()));
        assert!(!turned_around("打开记事本，哦不对，打开", "打开".len()), "already handled");
        assert!(!turned_around("打开记事本", "本".len()));
    }
}
