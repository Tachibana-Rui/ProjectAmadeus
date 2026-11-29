/* Small, dependency-free Markdown renderer for chat messages.
 *
 * It builds DOM nodes instead of HTML strings: every text run goes through
 * textContent, raw HTML is displayed as text, and only http(s)/mailto and
 * relative links become anchors. That keeps model output inert while still
 * supporting the usual headings, emphasis, code, lists, quotes and tables.
 */
'use strict';
window.AmadeusMarkdown = (() => {
  const SAFE_SCHEME = /^(?:https?:|mailto:)/i;
  const ESCAPABLE = /[\\`*_{}\[\]()#+\-.!>~|]/;
  const LIST_ITEM = /^(\s*)([-*+]|\d{1,9}[.)])\s+(.*)$/;
  const HEADING = /^ {0,3}(#{1,6})\s+(.*?)\s*#*\s*$/;
  const FENCE = /^ {0,3}(`{3,}|~{3,})\s*([^\s`]*)\s*$/;
  const HR = /^ {0,3}([-*_])(?:\s*\1){2,}\s*$/;
  const QUOTE = /^ {0,3}>\s?/;

  const element = (tag, className) => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    return node;
  };
  const textNode = value => document.createTextNode(String(value ?? ''));

  function safeUrl(raw) {
    const value = String(raw ?? '').trim();
    if (!value) return null;
    if (value.startsWith('#') || value.startsWith('/') && !value.startsWith('//')) return value;
    return SAFE_SCHEME.test(value) ? value : null;
  }

  function findClosing(source, from, marker) {
    let index = from;
    while ((index = source.indexOf(marker, index)) >= 0) {
      let slashes = 0;
      for (let back = index - 1; back >= 0 && source[back] === '\\'; back -= 1) slashes += 1;
      if (slashes % 2 === 0) return index;
      index += marker.length;
    }
    return -1;
  }

  const WORD_CHAR = /[A-Za-z0-9_]/;

  function underscoreCanOpen(value, index, marker) {
    const previous = index > 0 ? value[index - 1] : '';
    if (WORD_CHAR.test(previous)) return false;
    const next = value[index + marker.length] || '';
    return Boolean(next) && !/\s/.test(next);
  }

  function underscoreCanClose(value, index, marker) {
    const previous = value[index - 1] || '';
    if (!previous || /\s/.test(previous)) return false;
    const next = value[index + marker.length] || '';
    return !next || !WORD_CHAR.test(next);
  }

  function matchLink(source, start) {
    let depth = 0;
    let close = start;
    for (; close < source.length; close += 1) {
      const char = source[close];
      if (char === '\\') { close += 1; continue; }
      if (char === '[') depth += 1;
      else if (char === ']') { depth -= 1; if (depth === 0) break; }
    }
    if (close >= source.length || source[close + 1] !== '(') return null;
    let depthParen = 1;
    let quote = null;
    let end = close + 2;
    for (; end < source.length; end += 1) {
      const char = source[end];
      if (char === '\\') { end += 1; continue; }
      if (quote) { if (char === quote) quote = null; continue; }
      if (char === '"' || char === "'") { quote = char; continue; }
      if (char === '(') depthParen += 1;
      else if (char === ')') { depthParen -= 1; if (depthParen === 0) break; }
    }
    if (depthParen !== 0) return null;
    const label = source.slice(start + 1, close);
    const target = source.slice(close + 2, end).trim().replace(/^(\S+)\s+["'(].*$/u, '$1');
    return { label, href: target, end: end + 1 };
  }

  function appendLink(parent, label, href) {
    const url = safeUrl(href);
    if (url === null) {
      parseInline(label, parent);
      return;
    }
    const anchor = element('a');
    anchor.setAttribute('href', url);
    anchor.setAttribute('target', '_blank');
    anchor.setAttribute('rel', 'noopener noreferrer');
    parseInline(label || url, anchor);
    parent.append(anchor);
  }

  function isBareUrlBoundary(source, index) {
    if (index === 0) return true;
    return /[\s(（[【>：:，,；;、]/u.test(source[index - 1]);
  }

  function trimUrl(value) {
    let url = value.replace(/[.,;:!?，。；：！？]+$/u, '');
    // Drop unmatched trailing closing brackets/parens commonly appended to URLs.
    while (url && /[)\]}>]$/.test(url)) {
      const open = (url.match(/[(\[{<]/g) || []).length;
      const shut = (url.match(/[)\]}>]/g) || []).length;
      if (shut <= open) break;
      url = url.slice(0, -1);
    }
    return url;
  }

  function parseInline(source, parent) {
    const value = String(source ?? '').replace(/\r\n?/g, '\n');
    let buffer = '';
    let index = 0;
    const flush = () => {
      if (buffer) { parent.append(textNode(buffer)); buffer = ''; }
    };
    while (index < value.length) {
      const char = value[index];
      if (char === '\\' && index + 1 < value.length && ESCAPABLE.test(value[index + 1])) {
        buffer += value[index + 1]; index += 2; continue;
      }
      if (char === '\n') { flush(); parent.append(element('br')); index += 1; continue; }
      if (char === '`') {
        const run = /^`+/.exec(value.slice(index))[0];
        const close = value.indexOf(run, index + run.length);
        if (close >= 0) {
          flush();
          const code = element('code');
          code.textContent = value.slice(index + run.length, close).replace(/\n/g, ' ');
          parent.append(code);
          index = close + run.length;
          continue;
        }
      }
      if (char === '!' && value[index + 1] === '[') {
        const image = matchLink(value, index + 1);
        if (image) {
          flush();
          appendLink(parent, image.label || '图片', image.href);
          index = image.end;
          continue;
        }
      }
      if (char === '[') {
        const link = matchLink(value, index);
        if (link) {
          flush();
          appendLink(parent, link.label, link.href);
          index = link.end;
          continue;
        }
      }
      if (char === '<') {
        const auto = /^<((?:https?:\/\/|mailto:)[^<>\s]+)>/i.exec(value.slice(index));
        if (auto) {
          flush();
          appendLink(parent, auto[1], auto[1]);
          index += auto[0].length;
          continue;
        }
      }
      if (char === '*' || char === '_') {
        const strong = value.startsWith(char + char, index);
        const marker = strong ? char + char : char;
        if (char === '_' && !underscoreCanOpen(value, index, marker)) {
          buffer += char; index += 1; continue;
        }
        const close = findClosing(value, index + marker.length, marker);
        if (close > index + marker.length) {
          if (char === '_' && !underscoreCanClose(value, close, marker)) {
            buffer += char; index += 1; continue;
          }
          flush();
          const node = element(strong ? 'strong' : 'em');
          parseInline(value.slice(index + marker.length, close), node);
          parent.append(node);
          index = close + marker.length;
          continue;
        }
      }
      if (char === '~' && value.startsWith('~~', index)) {
        const close = findClosing(value, index + 2, '~~');
        if (close > index + 2) {
          flush();
          const node = element('del');
          parseInline(value.slice(index + 2, close), node);
          parent.append(node);
          index = close + 2;
          continue;
        }
      }
      if ((char === 'h' || char === 'H') && isBareUrlBoundary(value, index)) {
        const auto = /^https?:\/\/[^\s<>]+/i.exec(value.slice(index));
        if (auto) {
          const url = trimUrl(auto[0]);
          if (url.length > 8) {
            flush();
            appendLink(parent, url, url);
            index += url.length;
            continue;
          }
        }
      }
      buffer += char;
      index += 1;
    }
    flush();
  }

  function isTableSeparator(line) {
    const cells = splitRow(line);
    return cells.length > 0 && cells.every(cell => /^:?-{3,}:?$/.test(cell));
  }

  function splitRow(line) {
    let value = line.trim();
    if (value.startsWith('|')) value = value.slice(1);
    if (value.endsWith('|')) value = value.slice(0, -1);
    return value.split('|').map(cell => cell.trim());
  }

  function buildTable(lines, start) {
    const header = splitRow(lines[start]);
    const separator = splitRow(lines[start + 1]);
    if (header.length === 0 || header.length !== separator.length
        || !separator.every(cell => /^:?-{3,}:?$/.test(cell))) return null;
    const wrap = element('div', 'md-table');
    const table = element('table');
    const headRow = element('tr');
    header.forEach((cell, column) => {
      const th = element('th');
      const align = separator[column];
      if (align.startsWith(':') && align.endsWith(':')) th.className = 'md-align-center';
      else if (align.endsWith(':')) th.className = 'md-align-right';
      parseInline(cell, th);
      headRow.append(th);
    });
    const thead = element('thead'); thead.append(headRow); table.append(thead);
    let index = start + 2;
    const tbody = element('tbody');
    while (index < lines.length && lines[index].trim() && lines[index].includes('|')) {
      const cells = splitRow(lines[index]);
      const row = element('tr');
      for (let column = 0; column < header.length; column += 1) {
        const td = element('td');
        if (headRow.children[column]?.className) td.className = headRow.children[column].className;
        parseInline(cells[column] || '', td);
        row.append(td);
      }
      tbody.append(row);
      index += 1;
    }
    table.append(tbody); wrap.append(table);
    return { node: wrap, next: index };
  }

  function isBlockStart(line) {
    return HEADING.test(line) || FENCE.test(line) || HR.test(line) || QUOTE.test(line)
      || LIST_ITEM.test(line);
  }

  function buildList(lines, start) {
    const first = LIST_ITEM.exec(lines[start]);
    const ordered = /\d/.test(first[2]);
    const indent = first[1].length;
    const list = element(ordered ? 'ol' : 'ul');
    if (ordered) {
      const startAt = Number.parseInt(first[2], 10);
      if (Number.isSafeInteger(startAt) && startAt !== 1) list.setAttribute('start', String(startAt));
    }
    let index = start;
    while (index < lines.length) {
      const item = LIST_ITEM.exec(lines[index]);
      if (!item || item[1].length !== indent || /\d/.test(item[2]) !== ordered) break;
      let content = item[3];
      const task = /^\[([ xX])\]\s+([\s\S]*)$/.exec(content);
      const li = element('li');
      if (task) {
        const checkbox = element('input');
        checkbox.setAttribute('type', 'checkbox');
        checkbox.setAttribute('disabled', '');
        if (task[1].toLowerCase() === 'x') checkbox.checked = true;
        li.append(checkbox, textNode(' '));
        content = task[2];
      }
      parseInline(content, li);
      index += 1;
      const continuation = [];
      const continuationIndent = indent + 2;
      while (index < lines.length) {
        const line = lines[index];
        if (!line.trim()) {
          if (index + 1 < lines.length && /^\s{2,}\S/.test(lines[index + 1])) {
            continuation.push('');
            index += 1;
            continue;
          }
          break;
        }
        if (/^\s{2,}\S/.test(line)) {
          continuation.push(line.slice(Math.min(line.length, continuationIndent)));
          index += 1;
          continue;
        }
        break;
      }
      if (continuation.length) {
        const nested = element('div', 'md-nested');
        nested.append(render(continuation.join('\n')));
        li.append(nested);
      }
      list.append(li);
      if (index < lines.length && !lines[index].trim()) {
        let next = index;
        while (next < lines.length && !lines[next].trim()) next += 1;
        const candidate = next < lines.length ? LIST_ITEM.exec(lines[next]) : null;
        if (candidate && candidate[1].length === indent && /\d/.test(candidate[2]) === ordered) index = next;
        else break;
      }
    }
    return { node: list, next: index };
  }

  function render(source) {
    const fragment = document.createDocumentFragment();
    const lines = String(source ?? '').replace(/\r\n?/g, '\n').split('\n');
    let index = 0;
    while (index < lines.length) {
      const line = lines[index];
      if (!line.trim()) { index += 1; continue; }
      let match = FENCE.exec(line);
      if (match) {
        const fence = match[1];
        const language = match[2];
        index += 1;
        const body = [];
        const closing = new RegExp('^ {0,3}' + fence[0] + '{' + fence.length + ',}\\s*$');
        while (index < lines.length && !closing.test(lines[index])) { body.push(lines[index]); index += 1; }
        if (index < lines.length) index += 1;
        const pre = element('pre', 'md-code');
        const code = element('code');
        if (language) code.className = 'language-' + language.replace(/[^\w.+-]/g, '');
        code.textContent = body.join('\n');
        pre.append(code);
        fragment.append(pre);
        continue;
      }
      match = HEADING.exec(line);
      if (match) {
        const heading = element('h' + match[1].length);
        parseInline(match[2], heading);
        fragment.append(heading);
        index += 1;
        continue;
      }
      if (HR.test(line)) { fragment.append(element('hr')); index += 1; continue; }
      if (QUOTE.test(line)) {
        const quoted = [];
        while (index < lines.length && QUOTE.test(lines[index])) {
          quoted.push(lines[index].replace(QUOTE, ''));
          index += 1;
        }
        const quote = element('blockquote');
        quote.append(render(quoted.join('\n')));
        fragment.append(quote);
        continue;
      }
      if (line.includes('|') && index + 1 < lines.length && isTableSeparator(lines[index + 1])) {
        const table = buildTable(lines, index);
        if (table) { fragment.append(table.node); index = table.next; continue; }
      }
      if (LIST_ITEM.test(line)) {
        const list = buildList(lines, index);
        fragment.append(list.node);
        index = list.next;
        continue;
      }
      const paragraph = [];
      while (index < lines.length && lines[index].trim()) {
        if (paragraph.length && isBlockStart(lines[index])) break;
        paragraph.push(lines[index]);
        index += 1;
      }
      const p = element('p');
      parseInline(paragraph.join('\n'), p);
      fragment.append(p);
    }
    return fragment;
  }

  function renderInto(target, source) {
    target.replaceChildren(render(source));
  }

  function plainText(source) {
    const host = document.createElement('div');
    renderInto(host, source);
    return host.textContent;
  }

  return Object.freeze({ render, renderInto, plainText });
})();
