use super::export::{Block::*, ReportDocument};
use std::fmt::Write;

const HEAD: &str = r#"<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>换热计算报告 · SJTU-TPMSHX</title>
<style>
* { box-sizing:border-box }
body { margin:0; background:#edf0f4; color:#17283b; font:15px/1.65 system-ui,"Microsoft YaHei",sans-serif; font-variant-numeric:tabular-nums; overflow-wrap:anywhere }
main { margin:32px auto; background:white; width:min(100%,980px); padding:5% }
header { border-top:4px solid #8d1834; padding-top:14px; margin-bottom:24px }
header b { color:#8d1834; letter-spacing:.08em }
h1,h2,h3,p { margin:0 }
h1 { margin:12px 0; font-size:2em }
h2 { border-top:1px solid #9aaabc; margin:32px 0 8px; padding-top:14px; font-size:1.32em }
h3 { margin:22px 0 6px; font-size:1.1em }
mark { color:#162737; border:1px solid; padding:3px 9px; background:white; font-size:.9em; float:right }
p { margin:6px 0; white-space:pre-wrap }
.note,figcaption small { color:#45586e; font-size:.84em }
table { font-size:.94em; border-collapse:collapse; width:100%; margin:12px 0; table-layout:fixed }
th,td { padding:7px 9px; border-bottom:1px solid #c8d1dc; text-align:left; vertical-align:top }
thead { display:table-header-group; background:#f1f4f8 }
table:has(th:nth-child(6)) { table-layout:auto }
thead th { border-top:1px solid #8395a6 }
.pair { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:16px; margin:18px 0 }
figure { margin:0; min-width:0; display:flex; flex-direction:column }
figure:only-child { grid-column:1/-1 }
.frame { flex:none; aspect-ratio:16/10; border:1px solid #c8d1dc; display:grid; place-items:center; grid-template-rows:minmax(0,1fr); grid-template-columns:minmax(0,1fr) }
img { width:100%; height:100%; object-fit:contain }
figcaption { padding-top:6px; font-size:.88em; display:flex; flex-direction:column; flex:1 }
figcaption small { display:block; margin-top:auto; word-break:break-all }
@media screen and (max-width:640px) { .pair { grid-template-columns:1fr } main{margin:0;padding:4%} td,th{padding:4px} body{font-size:13px} }
@page { size:A4 portrait; margin:16mm 15mm }
@media print {
 body,main { margin:0; padding:0; width:auto; color:black; background:white; font-size:10pt }
 h1,h2,h3,header,thead { break-after:avoid }
 h2:not(:first-of-type) { break-before:page }
 figure,figcaption,.pair,mark,tr,.note,table { break-inside:avoid }
 h2 { margin-top:14pt;padding-top:7pt } h3 { margin-top:10pt }
 table { margin:7pt 0 } th,td { padding:4pt }
 .note,header b,figcaption small {color:#222}
}
</style></head><body><main>"#;
fn esc(s: &str) -> String {
    s.replace('&', "&amp;")
        .replace('<', "&lt;")
        .replace('>', "&gt;")
        .replace('"', "&quot;")
        .replace('\'', "&#39;")
}
pub fn render(doc: &ReportDocument) -> String {
    let mut s = HEAD.to_owned();
    write!(
        s,
        "<header><mark>{}</mark><b>SJTU-TPMSHX</b><h1>换热计算报告</h1><p>{}</p></header>",
        esc(doc.status),
        esc(&doc.recorded)
    )
    .unwrap();
    for block in &doc.blocks {
        match block {
            Chapter(t) => writeln!(s, "<h2>{}</h2>", esc(t)).unwrap(),
            Heading(t) => writeln!(s, "<h3>{}</h3>", esc(t)).unwrap(),
            Text(t) => writeln!(s, "<p>{}</p>", esc(t)).unwrap(),
            Foot(t) => writeln!(s, "<p class=\"note\">{}</p>", esc(t)).unwrap(),
            Table(labels, rows) => {
                s.push_str("<table><thead><tr>");
                for label in labels {
                    write!(s, "<th scope=\"col\">{}</th>", esc(label)).unwrap()
                }
                s.push_str("</tr></thead><tbody>");
                for row in rows {
                    s.push_str("<tr>");
                    for cell in row {
                        write!(s, "<td>{}</td>", esc(cell)).unwrap()
                    }
                    s.push_str("</tr>\n")
                }
                s.push_str("</tbody></table>\n");
            }
            Chart(p) => {
                s.push_str("<figure>");
                if let Some(data) = &p.encoded {
                    write!(s,"<img width=\"1600\" height=\"900\" alt=\"{}\" src=\"data:image/png;base64,{}\">",esc(&p.caption),data).unwrap();
                }
                writeln!(
                    s,
                    "<figcaption>{}<small>SHA-256　{}</small></figcaption></figure>",
                    esc(&p.caption),
                    esc(&p.digest)
                )
                .unwrap();
            }
            Pair(pics) => {
                s.push_str("<div class=\"pair\">");
                for p in pics {
                    s.push_str("<figure><div class=\"frame\">");
                    if let Some(data) = &p.encoded {
                        write!(
                            s,
                            "<img alt=\"{}\" src=\"data:image/png;base64,{}\">",
                            esc(&p.caption),
                            data
                        )
                        .unwrap()
                    } else {
                        s.push_str("图件不可用")
                    }
                    writeln!(
                        s,
                        "</div><figcaption>{}<small>SHA-256　{}</small></figcaption></figure>",
                        esc(&p.caption),
                        esc(&p.digest)
                    )
                    .unwrap()
                }
                s.push_str("</div>\n");
            }
        }
    }
    s.push_str("</main></body></html>\n");
    s
}
#[test]
fn literal() {
    assert_eq!(esc("<x a='&'>\""), "&lt;x a=&#39;&amp;&#39;&gt;&quot;")
}
