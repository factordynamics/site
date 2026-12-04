// Data-host outage: adds a dated notice to every HTML page of an already-built site, without rebuilding it, so a
// notice can ship while the data host (VITE_DATA_BASE) is unreachable and the normal build can't run. The notice
// sits outside #root, so the app's client-side navigation keeps it. The next normal build has no notice.
// Usage: node outage-banner.mjs <site dir> "<notice text>"
import { readdirSync, readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

const [dir, notice] = process.argv.slice(2)
if (!dir || !notice) throw new Error('usage: outage-banner.mjs <site dir> "<notice>"')
const x = (s) => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
const banner = `<div id="data-notice" role="status" style="background:#fff4d6;color:#4a3b0b;border-bottom:1px solid #ecd9a0;font:500 14px/1.45 Geist,system-ui,sans-serif;padding:10px 20px;text-align:center">${x(notice)}</div>`

let n = 0
let has = 0
const walk = (d) => {
  for (const e of readdirSync(d, { withFileTypes: true })) {
    const p = join(d, e.name)
    if (e.isDirectory()) walk(p)
    else if (e.name.endsWith('.html')) {
      const html = readFileSync(p, 'utf8')
      // A base that already carries a notice (an earlier outage deploy) gets the new text in its place.
      const out = html.includes('id="data-notice"') ? html.replace(/<div id="data-notice"[^]*?<\/div>/, () => banner) : html.replace(/<body[^>]*>/, (b) => `${b}\n    ${banner}`)
      if (out.includes('id="data-notice"')) has++
      if (out === html) continue
      writeFileSync(p, out)
      n++
    }
  }
}
walk(dir)
console.log(`data notice written to ${n} pages; ${has} pages carry it`)
if (!has) process.exit(1)
