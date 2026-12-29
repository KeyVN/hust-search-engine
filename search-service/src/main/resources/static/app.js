(() => {
  'use strict';

  const DEFAULT_STATE = {
    q: '',
    subdomain: '',
    docType: '',
    fromDate: '',
    toDate: '',
    page: 0,
    size: 10,
    useSynonyms: true,
    usePrf: false,
    prfK: 5,
    prfM: 5,
    debugOpen: false
  };

  const DEFAULT_FIELD_BOOSTS = {
    title: 3.0,
    title_ascii: 1.2,
    intro: 1.8,
    intro_ascii: 0.7,
    content: 1.0,
    content_ascii: 0.4
  };

  const BM25_FIELD_GROUPS = [
    { partTag: 'Phần 1', label: 'Tiêu đề', accented: 'title', ascii: 'title_ascii' },
    { partTag: 'Phần 2', label: 'Giới thiệu / Liên kết', accented: 'intro', ascii: 'intro_ascii' },
    { partTag: 'Phần 3', label: 'Nội dung văn bản', accented: 'content', ascii: 'content_ascii' }
  ];

  const HTML_ENTITY_MAP = {
    '&amp;': '&',
    '&lt;': '<',
    '&gt;': '>',
    '&quot;': '"',
    '&#39;': "'",
    '&#x27;': "'",
    '&apos;': "'"
  };

  let state = { ...DEFAULT_STATE };
  let facetsData = { subdomains: [], docTypes: [] };
  let globalCorpusStats = null;
  let facetsRequestSeq = 0;
  let activeAbortController = null;
  let lastResponse = null;

  const SUGGEST_DEBOUNCE_MS = 150;
  const SUGGEST_LIMIT = 8;
  let suggestTimer = null;
  let suggestAbortController = null;
  let suggestItems = [];
  let suggestActiveIndex = -1;

  // DOM Elements
  const el = {
    brandReset: document.getElementById('brand-reset'),

    searchForm: document.getElementById('search-form'),
    searchInput: document.getElementById('search-input'),
    searchShortcutHint: document.getElementById('search-shortcut-hint'),
    clearQueryBtn: document.getElementById('clear-query-btn'),
    suggestDropdown: document.getElementById('suggest-dropdown'),
    sampleChips: document.querySelectorAll('.sample-chip'),

    presetBtns: document.querySelectorAll('.preset-btn'),
    prfParamsBox: document.getElementById('prf-params-box'),
    rangePrfK: document.getElementById('range-prf-k'),
    inputPrfK: document.getElementById('input-prf-k'),
    rangePrfM: document.getElementById('range-prf-m'),
    inputPrfM: document.getElementById('input-prf-m'),

    clearFiltersBtn: document.getElementById('clear-filters-btn'),
    filterSubdomain: document.getElementById('filter-subdomain'),
    subdomainCountHint: document.getElementById('subdomain-count-hint'),
    subdomainFacetList: document.getElementById('subdomain-facet-list'),
    doctypeFacetList: document.getElementById('doctype-facet-list'),
    filterFromDate: document.getElementById('filter-from-date'),
    filterToDate: document.getElementById('filter-to-date'),

    resultsToolbar: document.getElementById('results-toolbar'),
    resultsSummary: document.getElementById('results-summary'),
    pageSizeSelect: document.getElementById('page-size-select'),
    toggleDebugBtn: document.getElementById('toggle-debug-btn'),
    activeFilters: document.getElementById('active-filters'),

    debugPanel: document.getElementById('debug-panel'),
    closeDebugBtn: document.getElementById('close-debug-btn'),
    debugFallbackBadge: document.getElementById('debug-fallback-badge'),
    debugFallbackWarning: document.getElementById('debug-fallback-warning'),
    debugSegmented: document.getElementById('debug-segmented'),
    debugAscii: document.getElementById('debug-ascii'),
    debugSynonyms: document.getElementById('debug-synonyms'),
    debugPrfTerms: document.getElementById('debug-prf-terms'),
    debugFieldBoosts: document.getElementById('debug-field-boosts'),

    welcomeState: document.getElementById('welcome-state'),
    welcomeStats: document.getElementById('welcome-stats'),
    loadingState: document.getElementById('loading-state'),
    errorState: document.getElementById('error-state'),
    errorMessage: document.getElementById('error-message'),
    retrySearchBtn: document.getElementById('retry-search-btn'),
    emptyState: document.getElementById('empty-state'),
    emptyMessage: document.getElementById('empty-message'),
    resultsList: document.getElementById('results-list'),
    pagination: document.getElementById('pagination')
  };

  // --- Utilities ---

  function clampInt(val, min, max, fallback) {
    const parsed = parseInt(val, 10);
    if (Number.isNaN(parsed)) return fallback;
    return Math.min(max, Math.max(min, parsed));
  }

  function parseBool(val, fallback) {
    if (val === null || val === undefined || val === '') return fallback;
    const lowered = String(val).toLowerCase();
    if (lowered === 'true' || lowered === '1') return true;
    if (lowered === 'false' || lowered === '0') return false;
    return fallback;
  }

  function formatNumber(n) {
    if (typeof n !== 'number' || Number.isNaN(n)) return '0';
    return n.toLocaleString('vi-VN');
  }

  function formatDate(value) {
    if (value === null || value === undefined || value === '') return null;
    const date = typeof value === 'number' ? new Date(value) : new Date(String(value));
    if (Number.isNaN(date.getTime())) return null;
    return date.toLocaleDateString('vi-VN', {
      day: '2-digit',
      month: '2-digit',
      year: 'numeric'
    });
  }

  function sanitizeUrl(rawUrl) {
    if (!rawUrl) return '#';
    try {
      const parsed = new URL(String(rawUrl), window.location.origin);
      if (parsed.protocol === 'http:' || parsed.protocol === 'https:') {
        return parsed.href;
      }
    } catch (_) {
      return '#';
    }
    return '#';
  }

  function formatDisplayUrl(rawUrl) {
    if (!rawUrl) return '';
    try {
      const parsed = new URL(String(rawUrl));
      const cleanPath = decodeURI(parsed.pathname).replace(/\/+$/, '');
      const segments = cleanPath.split('/').filter(Boolean);
      if (segments.length === 0) return parsed.host;
      if (segments.length <= 3) {
        return `${parsed.host} › ${segments.join(' › ')}`;
      }
      return `${parsed.host} › ${segments[0]} › … › ${segments[segments.length - 1]}`;
    } catch (_) {
      return String(rawUrl).replace(/^https?:\/\//i, '');
    }
  }

  function hasNonEmptyText(val) {
    return typeof val === 'string' && val.trim().length > 0;
  }

  function decodeBasicHtmlEntities(text) {
    return String(text).replace(/&(?:amp|lt|gt|quot|#39|#x27|apos);/gi, (entity) => {
      return HTML_ENTITY_MAP[entity.toLowerCase()] || entity;
    });
  }

  function formatBoostWeight(rawValue, fallbackValue) {
    const parsed = rawValue === null || rawValue === undefined || rawValue === '' ? NaN : Number(rawValue);
    const effective = Number.isFinite(parsed) && parsed >= 0 ? parsed : fallbackValue;
    return Number.isInteger(effective) ? effective.toFixed(1) : String(Number(effective.toFixed(2)));
  }

  function setStatusMessage(container, className, text) {
    container.textContent = '';
    const span = document.createElement('span');
    span.className = className;
    span.textContent = text;
    container.appendChild(span);
  }

  function syncSearchInputAffordances() {
    const hasText = Boolean(el.searchInput.value);
    el.clearQueryBtn.hidden = !hasText;
    if (el.searchShortcutHint) {
      const isFocused = document.activeElement === el.searchInput;
      el.searchShortcutHint.hidden = hasText || isFocused;
    }
  }

  function createSearchIcon(size = 15) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('width', String(size));
    svg.setAttribute('height', String(size));
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '1.75');
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    svg.setAttribute('aria-hidden', 'true');
    svg.classList.add('suggest-item-icon');

    const circle = document.createElementNS(ns, 'circle');
    circle.setAttribute('cx', '11');
    circle.setAttribute('cy', '11');
    circle.setAttribute('r', '7.5');
    const line = document.createElementNS(ns, 'line');
    line.setAttribute('x1', '20');
    line.setAttribute('y1', '20');
    line.setAttribute('x2', '16.35');
    line.setAttribute('y2', '16.35');
    svg.append(circle, line);
    return svg;
  }

  /**
   * XSS-safe snippet renderer:
   * Only allows <mark> and </mark> tags; all other HTML is rendered as literal text nodes.
   */
  function buildSafeSnippetFragment(rawSnippet) {
    const fragment = document.createDocumentFragment();
    if (!rawSnippet) return fragment;

    const parts = String(rawSnippet).split(/(<\/?mark>)/gi);
    let inMark = false;
    let currentMarkEl = null;

    for (const part of parts) {
      if (!part) continue;
      const lower = part.toLowerCase();
      if (lower === '<mark>') {
        if (!inMark) {
          inMark = true;
          currentMarkEl = document.createElement('mark');
        }
        continue;
      }
      if (lower === '</mark>') {
        if (inMark && currentMarkEl) {
          fragment.appendChild(currentMarkEl);
          currentMarkEl = null;
          inMark = false;
        }
        continue;
      }

      const textNode = document.createTextNode(decodeBasicHtmlEntities(part));
      if (inMark && currentMarkEl) {
        currentMarkEl.appendChild(textNode);
      } else {
        fragment.appendChild(textNode);
      }
    }

    if (inMark && currentMarkEl) {
      fragment.appendChild(currentMarkEl);
    }

    return fragment;
  }

  /**
   * Normalize facet buckets from /api/facets (server returns sorted [{ value, count }]).
   */
  function normalizeFacetEntries(raw) {
    if (!Array.isArray(raw)) return [];
    return raw
      .filter((item) => item && typeof item === 'object' && item.value)
      .map((item) => ({
        value: String(item.value),
        count: Number(item.count) || 0
      }));
  }

  // --- URL State Synchronization ---

  function readStateFromUrl() {
    const params = new URLSearchParams(window.location.search);
    return {
      q: (params.get('q') || '').trim(),
      subdomain: (params.get('subdomain') || '').trim(),
      docType: (params.get('docType') || '').trim(),
      fromDate: (params.get('fromDate') || '').trim(),
      toDate: (params.get('toDate') || '').trim(),
      page: clampInt(params.get('page'), 0, 10000, DEFAULT_STATE.page),
      size: clampInt(params.get('size'), 1, 50, DEFAULT_STATE.size),
      useSynonyms: parseBool(params.get('useSynonyms'), DEFAULT_STATE.useSynonyms),
      usePrf: parseBool(params.get('usePrf'), DEFAULT_STATE.usePrf),
      prfK: clampInt(params.get('prfK'), 1, 20, DEFAULT_STATE.prfK),
      prfM: clampInt(params.get('prfM'), 1, 15, DEFAULT_STATE.prfM),
      debugOpen: parseBool(params.get('debugOpen'), DEFAULT_STATE.debugOpen)
    };
  }

  function syncUrlFromState(replace = false) {
    const params = new URLSearchParams();
    if (state.q) params.set('q', state.q);
    if (state.subdomain) params.set('subdomain', state.subdomain);
    if (state.docType) params.set('docType', state.docType);
    if (state.fromDate) params.set('fromDate', state.fromDate);
    if (state.toDate) params.set('toDate', state.toDate);
    if (state.page > 0) params.set('page', String(state.page));
    if (state.size !== DEFAULT_STATE.size) params.set('size', String(state.size));
    if (state.useSynonyms !== DEFAULT_STATE.useSynonyms) params.set('useSynonyms', String(state.useSynonyms));
    if (state.usePrf !== DEFAULT_STATE.usePrf) params.set('usePrf', String(state.usePrf));
    if (state.usePrf && state.prfK !== DEFAULT_STATE.prfK) params.set('prfK', String(state.prfK));
    if (state.usePrf && state.prfM !== DEFAULT_STATE.prfM) params.set('prfM', String(state.prfM));
    if (state.debugOpen) params.set('debugOpen', 'true');

    const qs = params.toString();
    const newUrl = qs ? `${window.location.pathname}?${qs}` : window.location.pathname;
    if (replace) {
      window.history.replaceState(null, '', newUrl);
    } else {
      window.history.pushState(null, '', newUrl);
    }
  }

  function hasActiveFilters() {
    return Boolean(state.subdomain || state.docType || state.fromDate || state.toDate);
  }

  function syncControlsFromState() {
    el.searchInput.value = state.q;
    syncSearchInputAffordances();

    el.rangePrfK.value = String(state.prfK);
    el.inputPrfK.value = String(state.prfK);
    el.rangePrfM.value = String(state.prfM);
    el.inputPrfM.value = String(state.prfM);
    el.prfParamsBox.classList.toggle('disabled', !state.usePrf);
    el.rangePrfK.disabled = !state.usePrf;
    el.inputPrfK.disabled = !state.usePrf;
    el.rangePrfM.disabled = !state.usePrf;
    el.inputPrfM.disabled = !state.usePrf;

    el.filterSubdomain.value = state.subdomain;
    el.filterFromDate.value = state.fromDate;
    el.filterToDate.value = state.toDate;
    el.clearFiltersBtn.disabled = !hasActiveFilters();

    const sizeStr = String(state.size);
    if (Array.from(el.pageSizeSelect.options).some((o) => o.value === sizeStr)) {
      el.pageSizeSelect.value = sizeStr;
    }

    updatePresetButtons();
    renderFacetHighlights();
    renderActiveFilters();
    updateDebugVisibility();
  }

  function updatePresetButtons() {
    const activePreset =
      !state.useSynonyms && !state.usePrf
        ? 'baseline'
        : state.useSynonyms && !state.usePrf
          ? 'synonym'
          : !state.useSynonyms && state.usePrf
            ? 'prf'
            : 'both';

    el.presetBtns.forEach((btn) => {
      const isActive = btn.dataset.preset === activePreset;
      btn.classList.toggle('active', isActive);
      btn.setAttribute('aria-pressed', String(isActive));
    });
  }

  function updateDebugVisibility() {
    const show = Boolean(state.debugOpen && lastResponse);
    el.debugPanel.hidden = !show;
    el.toggleDebugBtn.setAttribute('aria-expanded', String(show));
    el.toggleDebugBtn.classList.toggle('active', show);
  }

  // --- API Calls ---

  function buildFacetsApiUrl() {
    const params = new URLSearchParams();
    if (state.q) params.set('q', state.q);
    if (state.subdomain) params.set('subdomain', state.subdomain);
    if (state.docType) params.set('docType', state.docType);
    if (state.fromDate) params.set('fromDate', state.fromDate);
    if (state.toDate) params.set('toDate', state.toDate);
    params.set('useSynonyms', String(state.useSynonyms));
    return `/api/facets?${params.toString()}`;
  }

  async function fetchFacets({ filtered = false, signal } = {}) {
    const reqId = ++facetsRequestSeq;
    const url = filtered ? buildFacetsApiUrl() : '/api/facets';
    try {
      const res = await fetch(url, { headers: { Accept: 'application/json' }, signal });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const data = await res.json();
      if (reqId !== facetsRequestSeq) return;

      const subdomains = normalizeFacetEntries(data.subdomains);
      const docTypes = normalizeFacetEntries(data.docTypes);

      if (!filtered) {
        const totalDocs = docTypes.reduce((sum, item) => sum + item.count, 0)
          || subdomains.reduce((sum, item) => sum + item.count, 0);
        globalCorpusStats = {
          totalDocs,
          subdomainCount: subdomains.length
        };
      }

      facetsData = { subdomains, docTypes };
      renderFacets();
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      if (reqId !== facetsRequestSeq) return;
      if (!filtered) {
        setStatusMessage(el.doctypeFacetList, 'muted-text', 'Chưa tải được danh sách bộ lọc');
      }
    }
  }

  function buildSearchApiUrl() {
    const params = new URLSearchParams();
    params.set('q', state.q);
    if (state.subdomain) params.set('subdomain', state.subdomain);
    if (state.docType) params.set('docType', state.docType);
    if (state.fromDate) params.set('fromDate', state.fromDate);
    if (state.toDate) params.set('toDate', state.toDate);
    params.set('page', String(state.page));
    params.set('size', String(state.size));
    params.set('useSynonyms', String(state.useSynonyms));
    params.set('usePrf', String(state.usePrf));
    params.set('prfK', String(state.prfK));
    params.set('prfM', String(state.prfM));
    params.set('debug', 'true');
    return `/api/search?${params.toString()}`;
  }

  async function executeSearch({ pushHistory = true } = {}) {
    syncControlsFromState();
    syncUrlFromState(!pushHistory);

    if (!state.q && !hasActiveFilters()) {
      if (activeAbortController) {
        activeAbortController.abort();
        activeAbortController = null;
      }
      lastResponse = null;
      showViewState('welcome');
      fetchFacets({ filtered: false });
      return;
    }

    if (activeAbortController) {
      activeAbortController.abort();
    }
    activeAbortController = new AbortController();

    showViewState('loading');
    fetchFacets({ filtered: true, signal: activeAbortController.signal });

    try {
      const res = await fetch(buildSearchApiUrl(), {
        headers: { Accept: 'application/json' },
        signal: activeAbortController.signal
      });
      if (!res.ok) {
        let errText = `Hệ thống tìm kiếm phản hồi lỗi (mã ${res.status}).`;
        try {
          const errJson = await res.json();
          if (errJson && (errJson.message || errJson.error)) {
            errText = `${errJson.error || 'Lỗi'}: ${errJson.message || res.status}`;
          }
        } catch (_) {
          // ignore JSON parse error
        }
        throw new Error(errText);
      }

      const data = await res.json();
      lastResponse = data;
      renderSearchResponse(data);
    } catch (err) {
      if (err && err.name === 'AbortError') return;
      el.errorMessage.textContent = err && err.message ? err.message : 'Máy chủ tạm thời không phản hồi. Vui lòng thử lại sau ít giây.';
      showViewState('error');
    }
  }

  // --- Rendering ---

  function showViewState(mode) {
    el.welcomeState.hidden = mode !== 'welcome';
    el.loadingState.hidden = mode !== 'loading';
    el.errorState.hidden = mode !== 'error';
    el.emptyState.hidden = mode !== 'empty';
    el.resultsList.hidden = mode !== 'results';
    el.pagination.hidden = mode !== 'results';

    const hasQueryContext = mode === 'results' || mode === 'empty';
    el.resultsToolbar.hidden = !hasQueryContext;
    if (!hasQueryContext) {
      el.debugPanel.hidden = true;
    } else {
      updateDebugVisibility();
    }
  }

  function renderFacets() {
    const subdomainTotalDocs = facetsData.subdomains.reduce((sum, item) => sum + item.count, 0);
    const subdomainCount = facetsData.subdomains.length;

    if (el.subdomainCountHint) {
      if (subdomainCount > 0) {
        el.subdomainCountHint.textContent = `${formatNumber(subdomainCount)} cổng`;
        el.subdomainCountHint.hidden = false;
      } else {
        el.subdomainCountHint.textContent = '';
        el.subdomainCountHint.hidden = true;
      }
    }

    if (el.welcomeStats) {
      el.welcomeStats.textContent = '';
      if (globalCorpusStats && globalCorpusStats.totalDocs > 0 && globalCorpusStats.subdomainCount > 0) {
        const strongDocs = document.createElement('strong');
        strongDocs.textContent = formatNumber(globalCorpusStats.totalDocs);
        const strongSubdomains = document.createElement('strong');
        strongSubdomains.textContent = formatNumber(globalCorpusStats.subdomainCount);
        el.welcomeStats.append('Đang lập chỉ mục ', strongDocs, ' tài liệu từ ', strongSubdomains, ' cổng thông tin Bách khoa.');
        el.welcomeStats.hidden = false;
      } else {
        el.welcomeStats.hidden = true;
      }
    }

    // Subdomain <select>
    const prevValue = state.subdomain;
    el.filterSubdomain.textContent = '';
    const defaultOpt = document.createElement('option');
    defaultOpt.value = '';
    defaultOpt.textContent = subdomainTotalDocs > 0
      ? `Tất cả cổng thông tin HUST (${formatNumber(subdomainTotalDocs)})`
      : 'Tất cả cổng thông tin HUST';
    el.filterSubdomain.appendChild(defaultOpt);

    facetsData.subdomains.forEach(({ value, count }) => {
      const opt = document.createElement('option');
      opt.value = value;
      opt.textContent = `${value} (${formatNumber(count)})`;
      el.filterSubdomain.appendChild(opt);
    });

    if (prevValue && !facetsData.subdomains.some((s) => s.value === prevValue)) {
      const customOpt = document.createElement('option');
      customOpt.value = prevValue;
      customOpt.textContent = `${prevValue} (0)`;
      el.filterSubdomain.appendChild(customOpt);
    }
    el.filterSubdomain.value = prevValue;

    // Subdomains clickable list (all subdomains inside scrollable container)
    el.subdomainFacetList.textContent = '';
    const displayedSubdomains = prevValue && !facetsData.subdomains.some((s) => s.value === prevValue)
      ? [{ value: prevValue, count: 0 }, ...facetsData.subdomains]
      : facetsData.subdomains;

    if (displayedSubdomains.length === 0) {
      setStatusMessage(el.subdomainFacetList, 'muted-text', 'Không có đơn vị phù hợp');
    } else {
      displayedSubdomains.forEach(({ value, count }) => {
        const li = document.createElement('li');
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'facet-item-btn';
        btn.dataset.subdomain = value;
        btn.title = value;

        const nameSpan = document.createElement('span');
        nameSpan.className = 'facet-name';
        nameSpan.textContent = value;

        const countSpan = document.createElement('span');
        countSpan.className = 'facet-count';
        countSpan.textContent = formatNumber(count);

        btn.appendChild(nameSpan);
        btn.appendChild(countSpan);
        btn.addEventListener('click', () => {
          state.subdomain = state.subdomain === value ? '' : value;
          state.page = 0;
          executeSearch();
        });

        li.appendChild(btn);
        el.subdomainFacetList.appendChild(li);
      });
    }

    // DocType chips
    el.doctypeFacetList.textContent = '';
    const displayedDocTypes = state.docType && !facetsData.docTypes.some((d) => d.value === state.docType)
      ? [...facetsData.docTypes, { value: state.docType, count: 0 }]
      : facetsData.docTypes;

    if (displayedDocTypes.length === 0) {
      setStatusMessage(el.doctypeFacetList, 'muted-text', 'Không có định dạng phù hợp');
    } else {
      displayedDocTypes.forEach(({ value, count }) => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'doctype-chip';
        btn.dataset.doctype = value;

        const labelText = document.createTextNode(`${value} `);
        const countSpan = document.createElement('span');
        countSpan.className = 'chip-count';
        countSpan.textContent = formatNumber(count);

        btn.appendChild(labelText);
        btn.appendChild(countSpan);
        btn.addEventListener('click', () => {
          state.docType = state.docType === value ? '' : value;
          state.page = 0;
          executeSearch();
        });

        el.doctypeFacetList.appendChild(btn);
      });
    }

    renderFacetHighlights();
  }

  function renderFacetHighlights() {
    el.subdomainFacetList.querySelectorAll('.facet-item-btn').forEach((btn) => {
      const isActive = btn.dataset.subdomain === state.subdomain;
      btn.classList.toggle('active', isActive);
      btn.setAttribute('aria-pressed', String(isActive));
    });
    el.doctypeFacetList.querySelectorAll('.doctype-chip').forEach((btn) => {
      const isActive = btn.dataset.doctype === state.docType;
      btn.classList.toggle('active', isActive);
      btn.setAttribute('aria-pressed', String(isActive));
    });
  }

  function renderActiveFilters() {
    el.activeFilters.textContent = '';
    const tags = [];
    if (state.subdomain) {
      tags.push({ label: `Tên miền: ${state.subdomain}`, clear: () => { state.subdomain = ''; } });
    }
    if (state.docType) {
      tags.push({ label: `Định dạng: ${state.docType.toUpperCase()}`, clear: () => { state.docType = ''; } });
    }
    if (state.fromDate) {
      tags.push({ label: `Từ ngày: ${state.fromDate}`, clear: () => { state.fromDate = ''; } });
    }
    if (state.toDate) {
      tags.push({ label: `Đến ngày: ${state.toDate}`, clear: () => { state.toDate = ''; } });
    }

    el.activeFilters.hidden = tags.length === 0;
    tags.forEach((tag) => {
      const span = document.createElement('span');
      span.className = 'active-filter-tag';
      span.appendChild(document.createTextNode(tag.label));

      const closeBtn = document.createElement('button');
      closeBtn.type = 'button';
      closeBtn.setAttribute('aria-label', `Bỏ bộ lọc ${tag.label}`);
      closeBtn.textContent = '×';
      closeBtn.addEventListener('click', () => {
        tag.clear();
        state.page = 0;
        executeSearch();
      });

      span.appendChild(closeBtn);
      el.activeFilters.appendChild(span);
    });
  }

  function createBoostRow(kindLabel, fieldName, weightText, isAscii) {
    const row = document.createElement('div');
    row.className = 'debug-boost-row';

    const fieldWrap = document.createElement('span');
    fieldWrap.className = 'debug-boost-field';
    fieldWrap.appendChild(document.createTextNode(kindLabel));

    const codeEl = document.createElement('code');
    codeEl.textContent = fieldName;
    fieldWrap.appendChild(codeEl);

    const valueEl = document.createElement('span');
    valueEl.className = isAscii ? 'debug-boost-value ascii' : 'debug-boost-value';
    valueEl.textContent = `^${weightText}`;

    row.append(fieldWrap, valueEl);
    return row;
  }

  function renderFieldBoosts(rawBoosts) {
    if (!el.debugFieldBoosts) return;
    el.debugFieldBoosts.textContent = '';

    const boosts = rawBoosts && typeof rawBoosts === 'object' ? rawBoosts : {};

    BM25_FIELD_GROUPS.forEach((group) => {
      const card = document.createElement('div');
      card.className = 'debug-boost-card';

      const head = document.createElement('div');
      head.className = 'debug-boost-head';

      const titleEl = document.createElement('span');
      titleEl.className = 'debug-boost-title';
      titleEl.textContent = group.label;

      const tagEl = document.createElement('span');
      tagEl.className = 'debug-boost-tag';
      tagEl.textContent = group.partTag;

      head.append(titleEl, tagEl);

      const rows = document.createElement('div');
      rows.className = 'debug-boost-rows';

      const accentedVal = formatBoostWeight(boosts[group.accented], DEFAULT_FIELD_BOOSTS[group.accented]);
      const asciiVal = formatBoostWeight(boosts[group.ascii], DEFAULT_FIELD_BOOSTS[group.ascii]);

      rows.append(
        createBoostRow('Có dấu', group.accented, accentedVal, false),
        createBoostRow('Không dấu', group.ascii, asciiVal, true)
      );

      card.append(head, rows);
      el.debugFieldBoosts.appendChild(card);
    });
  }

  function renderDebugPanel(debug) {
    const info = debug || {};
    const fallback = Boolean(info.tokenizerFallback);

    el.debugFallbackBadge.textContent = fallback ? 'Chế độ dự phòng' : 'PyVi hoạt động';
    el.debugFallbackBadge.classList.toggle('fallback', fallback);
    el.debugFallbackWarning.hidden = !fallback;

    el.debugSegmented.textContent = info.segmentedQuery || '—';
    el.debugAscii.textContent = info.asciiQuery || '—';

    renderTokenList(el.debugSynonyms, info.expandedSynonyms, 'synonym', state.useSynonyms ? 'Không có từ đồng nghĩa khớp' : 'Mở rộng đồng nghĩa đang tắt');
    renderTokenList(el.debugPrfTerms, info.prfTerms, 'prf', state.usePrf ? 'Không trích xuất được thuật ngữ PRF' : 'PRF đang tắt');
    renderFieldBoosts(info.fieldBoosts);
  }

  function renderTokenList(container, tokens, variant, emptyLabel) {
    container.textContent = '';
    const list = Array.isArray(tokens) ? tokens.filter(Boolean) : [];
    if (list.length === 0) {
      setStatusMessage(container, 'debug-empty', emptyLabel);
      return;
    }
    list.forEach((token) => {
      const chip = document.createElement('span');
      chip.className = `debug-token ${variant}`;
      chip.textContent = String(token);
      container.appendChild(chip);
    });
  }

  function renderSearchResponse(data) {
    const totalHits = Number(data.totalHits ?? 0);
    const page = Number(data.page ?? state.page);
    const size = Number(data.size ?? state.size);
    const tookMs = Number(data.tookMs ?? 0);
    const items = Array.isArray(data.items) ? data.items : [];

    // Summary
    el.resultsSummary.textContent = '';
    const strongHits = document.createElement('strong');
    strongHits.textContent = formatNumber(totalHits);
    const strongMs = document.createElement('strong');
    strongMs.textContent = `${formatNumber(tookMs)} ms`;
    el.resultsSummary.append('Tìm thấy ', strongHits, ' tài liệu trong ', strongMs);

    renderDebugPanel(data.debug);

    if (items.length === 0) {
      showViewState('empty');
      return;
    }

    el.resultsList.textContent = '';
    items.forEach((item) => {
      el.resultsList.appendChild(buildResultCard(item));
    });

    renderPagination(totalHits, page, size);
    showViewState('results');
  }

  function buildResultCard(item) {
    const li = document.createElement('li');
    li.className = 'result-card';

    // Top metadata strip
    const metaTop = document.createElement('div');
    metaTop.className = 'result-meta-top';

    const badges = document.createElement('div');
    badges.className = 'result-badges';

    const docType = String(item.docType || 'html').toLowerCase();
    const docTypeBadge = document.createElement('span');
    docTypeBadge.className = `badge badge-doctype badge-doctype-${docType.replace(/[^a-z0-9]/g, '')}`;
    docTypeBadge.textContent = docType.toUpperCase();
    badges.appendChild(docTypeBadge);

    if (item.subdomain) {
      const subBadge = document.createElement('span');
      subBadge.className = 'badge badge-subdomain';
      subBadge.textContent = String(item.subdomain);
      badges.appendChild(subBadge);
    }

    if (item.isScanned) {
      const scanBadge = document.createElement('span');
      scanBadge.className = 'badge badge-scanned';
      scanBadge.title = 'Tài liệu dạng ảnh quét: chỉ mục hóa qua tiêu đề, tên tệp và văn bản liên kết';
      scanBadge.textContent = 'Ảnh scan';
      badges.appendChild(scanBadge);
    }

    metaTop.appendChild(badges);

    if (typeof item.score === 'number' && !Number.isNaN(item.score)) {
      const scorePill = document.createElement('span');
      scorePill.className = 'score-pill';
      scorePill.title = 'Điểm tương đồng BM25';
      scorePill.textContent = `BM25 ${item.score.toFixed(3)}`;
      metaTop.appendChild(scorePill);
    }

    li.appendChild(metaTop);

    // Part 1: Highlighted title + compact readable path
    const safeHref = sanitizeUrl(item.url);
    const h3 = document.createElement('h3');
    h3.className = 'result-title';
    const link = document.createElement('a');
    link.href = safeHref;
    link.target = '_blank';
    link.rel = 'noopener noreferrer';
    if (hasNonEmptyText(item.titleHighlighted)) {
      link.appendChild(buildSafeSnippetFragment(item.titleHighlighted));
    } else {
      link.textContent = item.title || item.url || '(Chưa có tiêu đề)';
    }
    h3.appendChild(link);
    li.appendChild(h3);

    if (item.url) {
      const urlSpan = document.createElement('span');
      urlSpan.className = 'result-url';
      urlSpan.title = String(item.url);
      urlSpan.textContent = formatDisplayUrl(item.url);
      li.appendChild(urlSpan);
    }

    // Part 2 & 3: Intro/Inlink context and main content excerpt
    const hasIntro = hasNonEmptyText(item.introSnippet);
    const hasSnippet = hasNonEmptyText(item.snippet);
    if (hasIntro || hasSnippet) {
      const sections = document.createElement('div');
      sections.className = 'result-sections';

      if (hasIntro) {
        sections.appendChild(createResultSection({
          sectionClass: 'result-intro',
          snippetClass: 'result-intro-snippet',
          label: 'Giới thiệu & liên kết',
          rawText: item.introSnippet
        }));
      }

      if (hasSnippet) {
        sections.appendChild(createResultSection({
          sectionClass: 'result-content',
          snippetClass: 'result-content-snippet',
          label: hasIntro ? 'Trích đoạn nội dung' : '',
          rawText: item.snippet
        }));
      }

      li.appendChild(sections);
    }

    // Dates footer
    const pubDate = formatDate(item.publishedAt);
    const crawlDate = formatDate(item.crawledAt);
    if (pubDate || crawlDate) {
      const footer = document.createElement('div');
      footer.className = 'result-footer';
      if (pubDate) {
        const s = document.createElement('span');
        s.textContent = `Đăng ngày ${pubDate}`;
        footer.appendChild(s);
      }
      if (crawlDate) {
        const s = document.createElement('span');
        s.textContent = `Cập nhật ${crawlDate}`;
        footer.appendChild(s);
      }
      li.appendChild(footer);
    }

    return li;
  }

  function createResultSection({ sectionClass, snippetClass, label, rawText }) {
    const section = document.createElement('div');
    section.className = `result-section ${sectionClass}`;

    if (label) {
      const labelEl = document.createElement('span');
      labelEl.className = 'result-section-label';
      labelEl.textContent = label;
      section.appendChild(labelEl);
    }

    const p = document.createElement('p');
    p.className = snippetClass ? `result-snippet ${snippetClass}` : 'result-snippet';
    p.appendChild(buildSafeSnippetFragment(rawText));
    section.appendChild(p);
    return section;
  }

  function renderPagination(totalHits, currentPage, pageSize) {
    el.pagination.textContent = '';
    const totalPages = Math.ceil(totalHits / Math.max(1, pageSize));
    if (totalPages <= 1) {
      el.pagination.hidden = true;
      return;
    }

    const addBtn = (label, targetPage, { disabled = false, active = false } = {}) => {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'page-btn' + (active ? ' active' : '');
      btn.textContent = label;
      btn.disabled = disabled;
      if (active) {
        btn.setAttribute('aria-current', 'page');
      }
      if (!disabled && !active) {
        btn.addEventListener('click', () => {
          state.page = targetPage;
          executeSearch();
          window.scrollTo({ top: 0, behavior: 'smooth' });
        });
      }
      el.pagination.appendChild(btn);
    };

    addBtn('← Trước', currentPage - 1, { disabled: currentPage <= 0 });

    const pagesToShow = new Set([0, totalPages - 1]);
    for (let i = currentPage - 2; i <= currentPage + 2; i++) {
      if (i >= 0 && i < totalPages) pagesToShow.add(i);
    }
    const sorted = Array.from(pagesToShow).sort((a, b) => a - b);

    let prev = -1;
    sorted.forEach((p) => {
      if (prev !== -1 && p - prev > 1) {
        const ellipsis = document.createElement('span');
        ellipsis.className = 'page-ellipsis';
        ellipsis.textContent = '…';
        el.pagination.appendChild(ellipsis);
      }
      addBtn(String(p + 1), p, { active: p === currentPage });
      prev = p;
    });

    addBtn('Sau →', currentPage + 1, { disabled: currentPage >= totalPages - 1 });
    el.pagination.hidden = false;
  }

  // --- Autocomplete Suggestions ---

  function stripVietnameseDiacritics(str) {
    return String(str)
      .normalize('NFD')
      .replace(/[\u0300-\u036f]/g, '')
      .replace(/đ/g, 'd')
      .replace(/Đ/g, 'D');
  }

  function toAsciiLowerChar(ch) {
    return (stripVietnameseDiacritics(ch).charAt(0) || ch).toLowerCase();
  }

  function buildHighlightedSuggestionFragment(text, rawQuery) {
    const frag = document.createDocumentFragment();
    const safeText = String(text || '');
    const query = String(rawQuery || '').trim();
    if (!safeText || !query) {
      frag.appendChild(document.createTextNode(safeText));
      return frag;
    }

    // Build 1-to-1 length-preserving ASCII lowercase fold for diacritic-insensitive matching
    const foldedChars = [];
    for (const ch of safeText) {
      foldedChars.push(toAsciiLowerChar(ch));
    }
    const foldedText = foldedChars.join('');
    const foldedQuery = stripVietnameseDiacritics(query).toLowerCase().replace(/\s+/g, ' ').trim();

    const ranges = [];
    if (foldedQuery) {
      const idx = foldedText.indexOf(foldedQuery);
      if (idx !== -1) {
        ranges.push([idx, idx + foldedQuery.length]);
      } else {
        const qTokens = foldedQuery.split(' ').filter((t) => t.length > 0);
        for (const tok of qTokens) {
          const tIdx = foldedText.indexOf(tok);
          if (tIdx !== -1) {
            ranges.push([tIdx, tIdx + tok.length]);
          }
        }
      }
    }

    if (ranges.length === 0) {
      frag.appendChild(document.createTextNode(safeText));
      return frag;
    }

    ranges.sort((a, b) => a[0] - b[0]);
    const merged = [ranges[0]];
    for (let i = 1; i < ranges.length; i++) {
      const prev = merged[merged.length - 1];
      const curr = ranges[i];
      if (curr[0] <= prev[1]) {
        prev[1] = Math.max(prev[1], curr[1]);
      } else {
        merged.push(curr);
      }
    }

    const originalChars = Array.from(safeText);
    let cursor = 0;
    for (const [start, end] of merged) {
      if (start > cursor) {
        frag.appendChild(document.createTextNode(originalChars.slice(cursor, start).join('')));
      }
      const strong = document.createElement('strong');
      strong.textContent = originalChars.slice(start, end).join('');
      frag.appendChild(strong);
      cursor = end;
    }
    if (cursor < originalChars.length) {
      frag.appendChild(document.createTextNode(originalChars.slice(cursor).join('')));
    }
    return frag;
  }

  function closeSuggestDropdown() {
    if (suggestTimer) {
      clearTimeout(suggestTimer);
      suggestTimer = null;
    }
    if (suggestAbortController) {
      suggestAbortController.abort();
      suggestAbortController = null;
    }
    suggestItems = [];
    suggestActiveIndex = -1;
    if (el.suggestDropdown) {
      el.suggestDropdown.hidden = true;
      el.suggestDropdown.textContent = '';
    }
    el.searchInput.setAttribute('aria-expanded', 'false');
    el.searchInput.removeAttribute('aria-activedescendant');
  }

  function updateSuggestActiveHighlight() {
    if (!el.suggestDropdown) return;
    const nodes = el.suggestDropdown.querySelectorAll('.suggest-item');
    nodes.forEach((node, idx) => {
      const isActive = idx === suggestActiveIndex;
      node.classList.toggle('active', isActive);
      node.setAttribute('aria-selected', isActive ? 'true' : 'false');
      if (isActive) {
        el.searchInput.setAttribute('aria-activedescendant', node.id);
        node.scrollIntoView({ block: 'nearest' });
      }
    });
    if (suggestActiveIndex < 0) {
      el.searchInput.removeAttribute('aria-activedescendant');
    }
  }

  function selectSuggestion(item) {
    const selectedText = item && item.text ? item.text : '';
    if (!selectedText) return;
    el.searchInput.value = selectedText;
    syncSearchInputAffordances();
    closeSuggestDropdown();
    state.q = selectedText;
    state.page = 0;
    executeSearch();
  }

  function renderSuggestDropdown(items, query) {
    if (!el.suggestDropdown) return;
    suggestItems = Array.isArray(items) ? items : [];
    suggestActiveIndex = -1;
    el.suggestDropdown.textContent = '';

    if (suggestItems.length === 0) {
      el.suggestDropdown.hidden = true;
      el.searchInput.setAttribute('aria-expanded', 'false');
      return;
    }

    suggestItems.forEach((item, idx) => {
      const li = document.createElement('li');
      li.id = `suggest-option-${idx}`;
      li.className = 'suggest-item';
      li.setAttribute('role', 'option');
      li.setAttribute('aria-selected', 'false');

      const main = document.createElement('span');
      main.className = 'suggest-item-main';
      main.appendChild(createSearchIcon(15));

      const textSpan = document.createElement('span');
      textSpan.className = 'suggest-text';
      textSpan.appendChild(buildHighlightedSuggestionFragment(item.text, query));
      main.appendChild(textSpan);
      li.appendChild(main);

      if (item.source === 'synonym') {
        const badge = document.createElement('span');
        badge.className = 'suggest-badge synonym';
        badge.textContent = 'Đồng nghĩa';
        li.appendChild(badge);
      }

      li.addEventListener('mousedown', (e) => {
        e.preventDefault();
        selectSuggestion(item);
      });

      el.suggestDropdown.appendChild(li);
    });

    el.suggestDropdown.hidden = false;
    el.searchInput.setAttribute('aria-expanded', 'true');
  }

  function scheduleSuggestFetch(rawQuery) {
    if (suggestTimer) {
      clearTimeout(suggestTimer);
      suggestTimer = null;
    }
    const trimmed = String(rawQuery || '').trim();
    if (!trimmed) {
      closeSuggestDropdown();
      return;
    }
    suggestTimer = setTimeout(async () => {
      if (suggestAbortController) {
        suggestAbortController.abort();
      }
      suggestAbortController = new AbortController();
      const params = new URLSearchParams({ q: trimmed, limit: String(SUGGEST_LIMIT) });
      try {
        const resp = await fetch(`/api/suggest?${params.toString()}`, {
          signal: suggestAbortController.signal
        });
        if (!resp.ok) {
          closeSuggestDropdown();
          return;
        }
        const data = await resp.json();
        if (el.searchInput.value.trim() !== trimmed) return;
        renderSuggestDropdown(data.suggestions || [], trimmed);
      } catch (err) {
        if (err && err.name === 'AbortError') return;
        closeSuggestDropdown();
      }
    }, SUGGEST_DEBOUNCE_MS);
  }

  // --- Event Listeners ---

  function isEditableTarget(target) {
    if (!target) return false;
    const tag = target.tagName ? target.tagName.toUpperCase() : '';
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || Boolean(target.isContentEditable);
  }

  function bindEvents() {
    el.brandReset.addEventListener('click', (e) => {
      e.preventDefault();
      closeSuggestDropdown();
      state = { ...DEFAULT_STATE };
      executeSearch();
    });

    el.searchForm.addEventListener('submit', (e) => {
      e.preventDefault();
      if (suggestActiveIndex >= 0 && suggestItems[suggestActiveIndex]) {
        selectSuggestion(suggestItems[suggestActiveIndex]);
        return;
      }
      closeSuggestDropdown();
      state.q = el.searchInput.value.trim();
      state.page = 0;
      executeSearch();
    });

    el.searchInput.addEventListener('input', () => {
      syncSearchInputAffordances();
      scheduleSuggestFetch(el.searchInput.value);
    });

    el.searchInput.addEventListener('focus', syncSearchInputAffordances);
    el.searchInput.addEventListener('blur', syncSearchInputAffordances);

    el.searchInput.addEventListener('keydown', (e) => {
      const dropdownOpen = el.suggestDropdown && !el.suggestDropdown.hidden && suggestItems.length > 0;
      if (e.key === 'ArrowDown') {
        if (!dropdownOpen) return;
        e.preventDefault();
        suggestActiveIndex = (suggestActiveIndex + 1) % suggestItems.length;
        updateSuggestActiveHighlight();
      } else if (e.key === 'ArrowUp') {
        if (!dropdownOpen) return;
        e.preventDefault();
        suggestActiveIndex = suggestActiveIndex <= 0 ? suggestItems.length - 1 : suggestActiveIndex - 1;
        updateSuggestActiveHighlight();
      } else if (e.key === 'Escape') {
        if (dropdownOpen) {
          e.preventDefault();
          closeSuggestDropdown();
        } else {
          el.searchInput.blur();
        }
      }
    });

    // Global "/" shortcut to focus search input without leaking "/" into the field
    document.addEventListener('keydown', (e) => {
      if (e.key !== '/' || e.ctrlKey || e.metaKey || e.altKey) return;
      if (isEditableTarget(e.target)) return;
      e.preventDefault();
      e.stopPropagation();
      requestAnimationFrame(() => {
        el.searchInput.focus();
        el.searchInput.select();
      });
    });

    document.addEventListener('click', (e) => {
      if (!el.searchForm.contains(e.target)) {
        closeSuggestDropdown();
      }
    });

    el.clearQueryBtn.addEventListener('click', () => {
      el.searchInput.value = '';
      syncSearchInputAffordances();
      closeSuggestDropdown();
      state.q = '';
      state.page = 0;
      el.searchInput.focus();
      executeSearch();
    });

    el.sampleChips.forEach((chip) => {
      chip.addEventListener('click', () => {
        closeSuggestDropdown();
        state.q = chip.dataset.query || '';
        state.page = 0;
        executeSearch();
      });
    });

    // IR Presets
    el.presetBtns.forEach((btn) => {
      btn.addEventListener('click', () => {
        const p = btn.dataset.preset;
        state.useSynonyms = p === 'synonym' || p === 'both';
        state.usePrf = p === 'prf' || p === 'both';
        state.page = 0;
        if (state.q || hasActiveFilters()) {
          executeSearch();
        } else {
          syncControlsFromState();
          syncUrlFromState(true);
        }
      });
    });

    const bindPrfParam = (key, rangeEl, inputEl, min, max) => {
      const applyChange = (rawVal) => {
        state[key] = clampInt(rawVal, min, max, DEFAULT_STATE[key]);
        rangeEl.value = String(state[key]);
        inputEl.value = String(state[key]);
        state.page = 0;
        if (state.usePrf && (state.q || hasActiveFilters())) {
          executeSearch();
        }
      };
      rangeEl.addEventListener('change', () => applyChange(rangeEl.value));
      rangeEl.addEventListener('input', () => { inputEl.value = rangeEl.value; });
      inputEl.addEventListener('change', () => applyChange(inputEl.value));
    };

    bindPrfParam('prfK', el.rangePrfK, el.inputPrfK, 1, 20);
    bindPrfParam('prfM', el.rangePrfM, el.inputPrfM, 1, 15);

    // Filters
    const bindFilterChange = (inputEl, key) => {
      inputEl.addEventListener('change', () => {
        state[key] = inputEl.value;
        state.page = 0;
        executeSearch();
      });
    };

    bindFilterChange(el.filterSubdomain, 'subdomain');
    bindFilterChange(el.filterFromDate, 'fromDate');
    bindFilterChange(el.filterToDate, 'toDate');

    el.clearFiltersBtn.addEventListener('click', () => {
      state.subdomain = '';
      state.docType = '';
      state.fromDate = '';
      state.toDate = '';
      state.page = 0;
      executeSearch();
    });

    el.pageSizeSelect.addEventListener('change', () => {
      state.size = clampInt(el.pageSizeSelect.value, 1, 50, DEFAULT_STATE.size);
      state.page = 0;
      executeSearch();
    });

    // Query Debug toggle
    const toggleDebug = () => {
      state.debugOpen = !state.debugOpen;
      updateDebugVisibility();
      syncUrlFromState(true);
    };

    el.toggleDebugBtn.addEventListener('click', toggleDebug);
    el.closeDebugBtn.addEventListener('click', () => {
      state.debugOpen = false;
      updateDebugVisibility();
      syncUrlFromState(true);
    });

    el.retrySearchBtn.addEventListener('click', () => executeSearch({ pushHistory: false }));

    window.addEventListener('popstate', () => {
      state = readStateFromUrl();
      executeSearch({ pushHistory: false });
    });
  }

  // --- Init ---

  function init() {
    state = readStateFromUrl();
    bindEvents();
    syncControlsFromState();

    if (state.q || hasActiveFilters()) {
      executeSearch({ pushHistory: false });
    } else {
      fetchFacets({ filtered: false });
      showViewState('welcome');
    }
  }

  document.addEventListener('DOMContentLoaded', init);
})();
