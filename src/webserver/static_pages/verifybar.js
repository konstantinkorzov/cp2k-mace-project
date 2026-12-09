/**
 * The chain-verification strip of the panel (torrent style).
 *
 * The master says how many blocks it holds and which of them its own CP2K has
 * verified. The strip cuts the chain into cells IN ORDER and fills each cell by
 * the share of verified blocks in its slice, so verifying the last block fills
 * the last cell, verifying one in the middle fills a middle cell, and an
 * unchecked stretch stays empty - no smoothing.
 *
 * One file for both sides: in a browser it provides window.VerifyBar, on the
 * server module.exports (the panel's tests use require). Every text that comes
 * from a foreign process is escaped here: the label is a master name or an
 * address, not trusted HTML.
 */
(function (root, factory) {
    if (typeof module === 'object' && module.exports) module.exports = factory();
    else root.VerifyBar = factory();
}(typeof self !== 'undefined' ? self : this, function () {
    var GREEN = '47,133,90';        // rgba() of the panel's --green
    var EMPTY_ALPHA = 0.08;         // a cell with nothing verified

    function num(v) {
        var n = Number(v);
        return isFinite(n) && n > 0 ? Math.floor(n) : 0;
    }

    /** Share of verified blocks in one cell, 0..1. */
    function ratio(cell) {
        var count = num(cell && cell.count);
        if (!count) return 0;
        var done = num(cell && cell.done);
        return Math.min(1, Math.max(0, done / count));
    }

    function alpha(r) {
        return (EMPTY_ALPHA + (1 - EMPTY_ALPHA) * r).toFixed(2);
    }

    /** "43.6%" over the strip; "-" when the master did not answer. */
    function percent(data) {
        if (!data) return '-';
        var total = num(data.total);
        if (!total) return '0.0%';
        var p = Number(data.percent);
        if (!isFinite(p)) p = (num(data.verified) * 100) / total;
        return p.toFixed(1) + '%';
    }

    function esc(text) {
        return String(text === null || text === undefined ? '' : text)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }

    /** One <i> per cell; the title names the block range it stands for. */
    function cellsHtml(data) {
        var cells = (data && data.cells) || [];
        if (!cells.length) {
            return '<i class="vc" style="background:rgba(' + GREEN + ','
                + alpha(0) + ')"></i>';
        }
        var out = '';
        for (var i = 0; i < cells.length; i++) {
            var c = cells[i] || {};
            var from = num(c.from);
            var to = num(c.to);
            var range = from ? '#' + from + (to > from ? '-' + to : '') : '#' + (i + 1);
            out += '<i class="vc" style="background:rgba(' + GREEN + ','
                + alpha(ratio(c)) + ')" title="' + range + ': '
                + num(c.done) + '/' + num(c.count) + '"></i>';
        }
        return out;
    }

    function row(entry, opts) {
        opts = opts || {};
        var label = esc(entry && entry.label);
        var data = entry && entry.data;
        if (!data) {
            return '<div class="vbar-row"><div class="vbar-head">'
                + '<span class="vbar-name">' + label + '</span>'
                + '<span class="muted">' + esc(opts.unreachable || 'unreachable')
                + '</span></div></div>';
        }
        return '<div class="vbar-row"><div class="vbar-head">'
            + '<span class="vbar-name">' + label + '</span>'
            + '<span class="vbar-pct">' + percent(data) + '</span>'
            + '<span class="muted">' + num(data.verified) + ' / ' + num(data.total)
            + '</span></div>'
            + '<div class="vbar">' + cellsHtml(data) + '</div></div>';
    }

    /** rows: [{label, data}] -> HTML; an unanswered master is a muted line. */
    function render(rows, opts) {
        var list = rows || [];
        return list.map(function (entry) { return row(entry, opts); }).join('');
    }

    return {
        render: render,
        percent: percent,
        ratio: ratio,
        cellsHtml: cellsHtml,
        esc: esc,
    };
}));
