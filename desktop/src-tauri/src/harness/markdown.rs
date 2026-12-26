use super::export::{Block::*, ReportDocument};
use std::fmt::Write;
fn esc(s: &str) -> String {
    let mut result = String::new();
    for c in s.chars() {
        match c {
            '<' => result.push_str("&lt;"),
            '>' => result.push_str("&gt;"),
            '&' => result.push_str("&amp;"),
            '\\' | '|' | '\x60' | '*' | '_' | '[' | ']' | '!' | '~' | '#' | '$' => {
                result.push('\\');
                result.push(c)
            }
            '\r' | '\n' | '\t' => result.push(' '),
            _ => result.push(c),
        }
    }
    result
}
pub fn render(doc: &ReportDocument) -> String {
    let mut s = format!(
        "# 换热计算报告 · SJTU-TPMSHX\n\n**{}**　{}\n\n",
        esc(doc.status),
        esc(&doc.recorded)
    );
    for block in &doc.blocks {
        match block {
            Chapter(t) => writeln!(s, "## {}\n", esc(t)).unwrap(),
            Heading(t) => writeln!(s, "### {}\n", esc(t)).unwrap(),
            Text(t) => writeln!(s, "{}\n", esc(t)).unwrap(),
            Foot(t) => writeln!(s, "> {}\n", esc(t)).unwrap(),
            Table(labels, rows) => {
                writeln!(
                    s,
                    "| {} |\n|{}|",
                    labels
                        .iter()
                        .map(|t| esc(t))
                        .collect::<Vec<_>>()
                        .join(" | "),
                    vec!["---"; labels.len()].join("|")
                )
                .unwrap();
                for row in rows {
                    writeln!(
                        s,
                        "| {} |",
                        row.iter().map(|t| esc(t)).collect::<Vec<_>>().join(" | ")
                    )
                    .unwrap()
                }
                s.push('\n')
            }
            Chart(p) => {
                if let Some(data) = &p.encoded {
                    writeln!(s, "![扫描图](data:image/png;base64,{data})\n").unwrap()
                }
                writeln!(
                    s,
                    "{}\n\n> PNG SHA-256　{}\n",
                    esc(&p.caption),
                    esc(&p.digest)
                )
                .unwrap()
            }
            Pair(pics) => {
                for p in pics {
                    if let Some(data) = &p.encoded {
                        writeln!(s, "![场图](data:image/png;base64,{data})\n").unwrap()
                    }
                    writeln!(s, "{}\n\n> SHA-256　{}\n", esc(&p.caption), esc(&p.digest)).unwrap()
                }
            }
        }
    }
    s
}
#[test]
fn literal() {
    assert_eq!(esc("<x>|[]\x60\n"), "&lt;x&gt;\\|\\[\\]\\\x60 ")
}
