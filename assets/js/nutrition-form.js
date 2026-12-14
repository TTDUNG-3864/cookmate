// Shared recipe ingredient autocomplete, AI/DB lookup, unit validation & live nutrition calculator
(function (global) {
  'use strict';

  var NUTRIENTS = ['calories', 'protein', 'fat', 'carbs', 'fiber'];
  var NUTRIENT_LABELS = {
    calories: 'Calo',
    protein: 'Chất đạm (Protein)',
    fat: 'Chất béo (Fat)',
    carbs: 'Tinh bột (Carbs)',
    fiber: 'Chất xơ (Fiber)'
  };
  var SUPPORTED_UNITS = {
    g: { dim: 'mass', mult: 1, label: 'g' },
    kg: { dim: 'mass', mult: 1000, label: 'kg' },
    ml: { dim: 'volume', mult: 1, label: 'ml' },
    l: { dim: 'volume', mult: 1000, label: 'l' },
    'lít': { dim: 'volume', mult: 1000, label: 'l' },
    lit: { dim: 'volume', mult: 1000, label: 'l' }
  };

  var _activeCtx = null;
  var _docClickBound = false;

  function escapeText(str) {
    return String(str == null ? '' : str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function normalizeNfc(text) {
    var s = String(text || '');
    if (s.normalize) s = s.normalize('NFC');
    return s.toLowerCase().replace(/\s+/g, ' ').trim();
  }

  function normalizeAscii(text) {
    var s = String(text || '');
    if (s.normalize) s = s.normalize('NFKC').normalize('NFD').replace(/[\u0300-\u036f]/g, '');
    return s.toLowerCase().replace(/đ/g, 'd').replace(/[^a-z0-9]+/g, ' ').replace(/\s+/g, ' ').trim();
  }

  function isFiniteNum(v) {
    if (v === null || v === undefined || v === '') return false;
    var n = Number(v);
    return !isNaN(n) && isFinite(n);
  }

  function parsePositiveAmount(raw) {
    if (raw === null || raw === undefined) return null;
    var s = String(raw).trim().replace(',', '.');
    if (!s) return null;
    var n = parseFloat(s);
    if (isNaN(n) || !isFinite(n) || n <= 0) return null;
    return n;
  }

  function roundMacro(val, decimals) {
    var d = decimals === undefined ? 1 : decimals;
    var factor = Math.pow(10, d);
    return Math.round(val * factor) / factor;
  }

  function parseUnitInfo(rawUnit) {
    var u = normalizeNfc(rawUnit);
    if (!u) return { status: 'missing', raw: '' };
    if (SUPPORTED_UNITS[u]) {
      return {
        status: 'valid',
        raw: rawUnit.trim(),
        canonical: SUPPORTED_UNITS[u].label,
        dim: SUPPORTED_UNITS[u].dim,
        mult: SUPPORTED_UNITS[u].mult
      };
    }
    return { status: 'unsupported', raw: rawUnit.trim() };
  }

  function extractPer100(source) {
    if (!source || typeof source !== 'object') return null;
    var p = (source.per100 && typeof source.per100 === 'object') ? source.per100 : source;
    var out = {};
    var hasAnyKey = false;
    NUTRIENTS.forEach(function (k) {
      if (p[k] !== undefined) {
        hasAnyKey = true;
        out[k] = isFiniteNum(p[k]) ? Number(p[k]) : null;
      } else {
        out[k] = null;
      }
    });
    return hasAnyKey ? out : null;
  }

  function makeLookupKey(name, unit) {
    return normalizeAscii(name) + '|' + normalizeNfc(unit);
  }

  function ensureUnitDatalist() {
    if (typeof document === 'undefined' || !document.body) return;
    if (document.getElementById('cmSupportedUnitsList')) return;
    var dl = document.createElement('datalist');
    dl.id = 'cmSupportedUnitsList';
    dl.innerHTML = '<option value="g"></option><option value="kg"></option><option value="ml"></option><option value="l"></option>';
    document.body.appendChild(dl);
  }

  function getRows(ctx) {
    if (!ctx || !ctx.listEl) return [];
    return Array.prototype.slice.call(ctx.listEl.querySelectorAll('.ingredient-row'));
  }

  function friendlyDataSource(raw) {
    var s = String(raw || '').trim();
    if (!s) return '';
    if (/^cookmate\s+seeded\s+database$/i.test(s)) return 'Hệ thống CookMate';
    return s;
  }

  function getLocalSuggestions(query, limit) {
    var maxItems = limit || 10;
    if (typeof CookMateStorage === 'undefined' || typeof CookMateStorage.getAllIngredients !== 'function') {
      return [];
    }
    var all = CookMateStorage.getAllIngredients() || [];
    if (!all.length) return [];

    var qNorm = normalizeAscii(query || '');
    if (!qNorm) {
      var popularNames = [
        'thit heo (nac)', 'thit bo', 'thit ga (uc)', 'tom su', 'trung ga',
        'ca chua', 'hanh tim', 'toi', 'nuoc mam', 'dau hu', 'ca basa', 'rau muong'
      ];
      return all.slice().sort(function (a, b) {
        var ap = popularNames.indexOf(normalizeAscii(a.name || ''));
        var bp = popularNames.indexOf(normalizeAscii(b.name || ''));
        if (ap !== -1 || bp !== -1) {
          if (ap === -1) return 1;
          if (bp === -1) return -1;
          return ap - bp;
        }
        var au = Number(a.usageCount || 0);
        var bu = Number(b.usageCount || 0);
        if (au !== bu) return bu - au;
        var av = (a.nutritionStatus === 'verified' || isFiniteNum(a.calories)) ? 1 : 0;
        var bv = (b.nutritionStatus === 'verified' || isFiniteNum(b.calories)) ? 1 : 0;
        if (av !== bv) return bv - av;
        return String(a.name || '').localeCompare(String(b.name || ''), 'vi');
      }).slice(0, maxItems);
    }

    var scored = [];
    for (var i = 0; i < all.length; i++) {
      var item = all[i];
      if (!item || !item.name) continue;
      var nameNorm = normalizeAscii(item.name);
      var catNorm = normalizeAscii(item.category || '');
      var aliases = Array.isArray(item.aliases) ? item.aliases : [];
      var score = 0;
      if (nameNorm === qNorm) score = 100;
      else if (nameNorm.indexOf(qNorm) === 0) score = 80;
      else if (nameNorm.indexOf(qNorm) !== -1) score = 60;
      else {
        for (var j = 0; j < aliases.length; j++) {
          var aNorm = normalizeAscii(aliases[j]);
          if (aNorm && aNorm.indexOf(qNorm) !== -1) {
            score = 50;
            break;
          }
        }
        if (!score && catNorm && catNorm.indexOf(qNorm) !== -1) score = 30;
      }
      if (score > 0) {
        scored.push({ item: item, score: score });
      }
    }
    scored.sort(function (a, b) {
      if (b.score !== a.score) return b.score - a.score;
      return String(a.item.name || '').localeCompare(String(b.item.name || ''), 'vi');
    });
    return scored.slice(0, maxItems).map(function (s) { return s.item; });
  }

  function closeDropdown(row) {
    if (!row) return;
    var dd = row.querySelector('.cm-ing-dropdown');
    if (dd) {
      dd.hidden = true;
      dd.style.display = 'none';
      dd.innerHTML = '';
    }
    var toggle = row.querySelector('.cm-ing-toggle-btn');
    if (toggle) {
      toggle.classList.remove('is-open');
      toggle.setAttribute('aria-expanded', 'false');
    }
    row._ddActiveIdx = -1;
    row._ddItems = [];
  }

  function closeAllDropdowns(exceptRow) {
    if (!_activeCtx) return;
    getRows(_activeCtx).forEach(function (r) {
      if (r !== exceptRow) closeDropdown(r);
    });
  }

  function clearDuplicateFeedback(row) {
    if (!row) return;
    row.classList.remove('ingredient-row--dup-error');
    var el = row.querySelector('.ingredient-row__dup-error');
    if (el) {
      el.style.display = 'none';
      el.textContent = '';
    }
  }

  function showDuplicateFeedback(row, existingRow, ingName) {
    if (!row) return;
    row.classList.add('ingredient-row--dup-error');
    var el = row.querySelector('.ingredient-row__dup-error');
    if (el) {
      el.innerHTML = '<i class="fa-solid fa-circle-exclamation"></i> Nguyên liệu <strong>' +
        escapeText(ingName) + '</strong> đã tồn tại trong công thức. Vui lòng chỉnh số lượng ở dòng đã có.';
      el.style.display = 'flex';
    }
    if (existingRow) {
      existingRow.classList.add('ingredient-row--dup-highlight');
      setTimeout(function () {
        existingRow.classList.remove('ingredient-row--dup-highlight');
      }, 1800);
    }
    if (typeof CookMateUI !== 'undefined' && typeof CookMateUI.showToast === 'function') {
      CookMateUI.showToast('Nguyên liệu "' + ingName + '" đã có trong danh sách. Hãy chỉnh số lượng ở dòng hiện có.', 'warning');
    }
  }

  function findDuplicateRow(ctx, currentRow, candidateId, candidateName) {
    var rows = getRows(ctx);
    var normCandName = normalizeAscii(candidateName);
    var hasCandId = isFiniteNum(candidateId) && Number(candidateId) > 0;
    for (var i = 0; i < rows.length; i++) {
      var r = rows[i];
      if (r === currentRow) continue;
      var otherId = r.getAttribute('data-ingredient-id');
      if (hasCandId && otherId && String(otherId) === String(candidateId)) {
        return r;
      }
      var otherNameEl = r.querySelector('.ingredient-name');
      var otherName = otherNameEl ? otherNameEl.value.trim() : '';
      if (normCandName && otherName && normalizeAscii(otherName) === normCandName) {
        return r;
      }
    }
    return null;
  }

  function bindRowStructure(row) {
    if (row.querySelector('.ingredient-row__main')) return;

    var fields = row.querySelector('.dynamic-row-fields');
    var delBtn = row.querySelector('.dynamic-row-delete');
    var nameInput = row.querySelector('.ingredient-name');
    var amountInput = row.querySelector('.ingredient-amount');
    var unitInput = row.querySelector('.ingredient-unit');

    if (!fields || !nameInput || !amountInput || !unitInput) return;

    // Wrap name input for custom styled autocomplete dropdown (disable ugly native datalist)
    var nameWrap = document.createElement('div');
    nameWrap.className = 'ingredient-name-wrap';
    nameInput.removeAttribute('list');
    nameInput.setAttribute('autocomplete', 'off');
    fields.insertBefore(nameWrap, nameInput);
    nameWrap.appendChild(nameInput);

    var toggleBtn = document.createElement('button');
    toggleBtn.type = 'button';
    toggleBtn.className = 'cm-ing-toggle-btn';
    toggleBtn.setAttribute('aria-label', 'Mở gợi ý nguyên liệu');
    toggleBtn.setAttribute('aria-expanded', 'false');
    toggleBtn.title = 'Chọn nguyên liệu gợi ý';
    toggleBtn.innerHTML = '<i class="fa-solid fa-chevron-down"></i>';
    nameWrap.appendChild(toggleBtn);

    var dropdown = document.createElement('div');
    dropdown.className = 'cm-ing-dropdown';
    dropdown.setAttribute('role', 'listbox');
    dropdown.hidden = true;
    dropdown.style.display = 'none';
    nameWrap.appendChild(dropdown);

    // Wrap unit input with quick unit chips (no ugly native datalist bar)
    var unitWrap = document.createElement('div');
    unitWrap.className = 'ingredient-unit-wrap';
    unitInput.removeAttribute('list');
    unitInput.setAttribute('autocomplete', 'off');
    unitInput.setAttribute('placeholder', 'Đơn vị (g, kg, ml, l)');
    fields.insertBefore(unitWrap, unitInput);
    unitWrap.appendChild(unitInput);

    var quickPills = document.createElement('div');
    quickPills.className = 'cm-unit-quick-pills';
    ['g', 'kg', 'ml', 'l'].forEach(function (u) {
      var chip = document.createElement('button');
      chip.type = 'button';
      chip.className = 'cm-unit-chip';
      chip.setAttribute('data-unit', u);
      chip.textContent = u;
      quickPills.appendChild(chip);
    });
    unitWrap.appendChild(quickPills);

    // Build main action bar
    var mainLine = document.createElement('div');
    mainLine.className = 'ingredient-row__main';
    mainLine.appendChild(fields);

    var lookupBtn = document.createElement('button');
    lookupBtn.type = 'button';
    lookupBtn.className = 'btn btn-icon ingredient-lookup-btn';
    lookupBtn.title = 'Tra cứu dinh dưỡng';
    lookupBtn.setAttribute('aria-label', 'Tra cứu dinh dưỡng');
    lookupBtn.innerHTML = '<i class="fa-solid fa-magnifying-glass"></i>';
    mainLine.appendChild(lookupBtn);

    if (delBtn) {
      mainLine.appendChild(delBtn);
    }

    var feedback = document.createElement('div');
    feedback.className = 'ingredient-row__feedback';
    feedback.innerHTML =
      '<div class="ingredient-row__status-line">' +
        '<span class="nutr-status-pill nutr-status-pill--idle"><i class="fa-solid fa-magnifying-glass"></i> Chưa liên kết dinh dưỡng</span>' +
        '<span class="nutr-source-hint"></span>' +
      '</div>' +
      '<div class="ingredient-row__macros"></div>' +
      '<div class="ingredient-row__unit-warning" style="display:none;"></div>' +
      '<div class="ingredient-row__dup-error" style="display:none;"></div>';

    row.innerHTML = '';
    row.classList.add('has-nutrition-ui');
    row.appendChild(mainLine);
    row.appendChild(feedback);
  }

  function applyMetaToRow(row, meta, skipUnitDefault) {
    if (!row || !meta) return;
    var ingId = meta.ingredientId || meta.id;
    if (isFiniteNum(ingId) && Number(ingId) > 0) {
      row.setAttribute('data-ingredient-id', String(Math.floor(Number(ingId))));
    } else {
      row.removeAttribute('data-ingredient-id');
    }

    var per100 = extractPer100(meta);
    var status = meta.nutritionStatus || meta.nutrition_status || (ingId ? 'verified' : '');
    var baseUnit = meta.baseUnit || meta.base_unit || '';
    if (!baseUnit && meta.unit && /ml/i.test(String(meta.unit))) baseUnit = 'ml';
    if (!baseUnit && ingId) baseUnit = 'g';

    row._cmMeta = {
      ingredientId: isFiniteNum(ingId) && Number(ingId) > 0 ? Math.floor(Number(ingId)) : null,
      name: meta.name || meta.ingredient_name || (row.querySelector('.ingredient-name') ? row.querySelector('.ingredient-name').value.trim() : ''),
      baseUnit: baseUnit,
      nutritionStatus: status,
      per100: per100,
      dataSource: meta.dataSource || meta.data_source || '',
      sourceUrl: meta.sourceUrl || meta.source_url || '',
      errorCode: meta.errorCode || null,
      lookupMessage: meta.lookupMessage || meta.lookupError || ''
    };

    var unitEl = row.querySelector('.ingredient-unit');
    if (!skipUnitDefault && unitEl && !unitEl.value.trim() && baseUnit) {
      unitEl.value = baseUnit;
    }

    if (row._cmMeta.name && row._cmMeta.ingredientId) {
      row._lastLookupKey = makeLookupKey(row._cmMeta.name, unitEl ? unitEl.value.trim() : '');
    }
  }

  function renderDropdown(ctx, row, items, query, stateInfo) {
    var dd = row.querySelector('.cm-ing-dropdown');
    if (!dd) return;
    stateInfo = stateInfo || {};
    row._ddItems = Array.isArray(items) ? items : [];
    row._ddActiveIdx = -1;

    var qClean = String(query || '').trim();
    var headerRight = stateInfo.loading
      ? 'Đang tìm...'
      : (qClean ? (row._ddItems.length + ' kết quả') : 'Gõ để lọc nhanh');
    var html =
      '<div class="cm-ing-dropdown__header">' +
        '<span><i class="fa-solid fa-carrot"></i> ' + (qClean ? 'Gợi ý phù hợp' : 'Nguyên liệu phổ biến') + '</span>' +
        '<span class="cm-ing-dropdown__hint">' + escapeText(headerRight) + '</span>' +
      '</div>';

    if (stateInfo.loading) {
      html += '<div class="cm-ing-dropdown__state"><i class="fa-solid fa-spinner fa-spin"></i> Đang tìm kiếm nguyên liệu...</div>';
    } else if (stateInfo.error) {
      html += '<div class="cm-ing-dropdown__state cm-ing-dropdown__state--error">' +
        '<i class="fa-solid fa-triangle-exclamation"></i> ' + escapeText(stateInfo.error) +
        '</div>';
    } else if (row._ddItems.length > 0) {
      html += '<div class="cm-ing-dropdown__grid">' + row._ddItems.map(function (item, idx) {
        var bUnit = item.baseUnit || item.base_unit || 'g';
        var kcalText = isFiniteNum(item.calories) ? (Math.round(Number(item.calories)) + ' kcal / 100' + bUnit) : 'Chưa có calo';
        var st = item.nutritionStatus || item.nutrition_status || 'verified';
        var badgeHtml = '';
        if (st === 'verified') {
          badgeHtml = '<span class="cm-ing-dd-badge cm-ing-dd-badge--verified">Chuẩn</span>';
        } else if (st === 'pending_verification') {
          badgeHtml = '<span class="cm-ing-dd-badge cm-ing-dd-badge--pending">Chờ duyệt</span>';
        } else {
          badgeHtml = '<span class="cm-ing-dd-badge cm-ing-dd-badge--missing">Chưa đủ</span>';
        }
        return '<button type="button" class="cm-ing-dropdown__item" role="option" data-dd-idx="' + idx + '">' +
          '<div class="cm-ing-dropdown__title">' +
            '<span class="cm-ing-dropdown__name">' + escapeText(item.name) + '</span>' +
            badgeHtml +
          '</div>' +
          '<div class="cm-ing-dropdown__meta">' +
            (item.category ? '<span>' + escapeText(item.category) + '</span> • ' : '') +
            '<span>' + escapeText(kcalText) + '</span>' +
          '</div>' +
        '</button>';
      }).join('') + '</div>';
    } else {
      html += '<div class="cm-ing-dropdown__empty">Không tìm thấy "' + escapeText(qClean) + '" trong danh sách sẵn có.</div>';
    }

    if (qClean.length >= 2 && !stateInfo.loading) {
      html += '<button type="button" class="cm-ing-dropdown__footer" data-dd-lookup="1">' +
        '<i class="fa-solid fa-wand-magic-sparkles"></i> ' +
        '<span>Tra cứu dinh dưỡng cho "<strong>' + escapeText(qClean) + '</strong>"</span>' +
      '</button>';
    }

    dd.innerHTML = html;
    dd.hidden = false;
    dd.style.display = 'block';
    var toggle = row.querySelector('.cm-ing-toggle-btn');
    if (toggle) {
      toggle.classList.add('is-open');
      toggle.setAttribute('aria-expanded', 'true');
    }
  }

  function updateDropdownHighlight(row) {
    var dd = row.querySelector('.cm-ing-dropdown');
    if (!dd) return;
    var btns = dd.querySelectorAll('.cm-ing-dropdown__item');
    for (var i = 0; i < btns.length; i++) {
      if (i === row._ddActiveIdx) {
        btns[i].classList.add('is-active');
        if (btns[i].scrollIntoView) {
          try { btns[i].scrollIntoView({ block: 'nearest' }); } catch (e) {}
        }
      } else {
        btns[i].classList.remove('is-active');
      }
    }
  }

  function selectDropdownItem(ctx, row, item) {
    if (!item) return;
    var dup = findDuplicateRow(ctx, row, item.id, item.name);
    if (dup) {
      closeDropdown(row);
      showDuplicateFeedback(row, dup, item.name);
      return;
    }
    clearDuplicateFeedback(row);
    var nameInput = row.querySelector('.ingredient-name');
    if (nameInput) nameInput.value = item.name || '';
    applyMetaToRow(row, item, false);
    closeDropdown(row);
    recalculateAll(ctx);
  }

  function triggerLookupForRow(ctx, row, forceRetry) {
    if (!row) return Promise.resolve(null);
    var nameInput = row.querySelector('.ingredient-name');
    var unitInput = row.querySelector('.ingredient-unit');
    var name = nameInput ? nameInput.value.trim() : '';
    var unit = unitInput ? unitInput.value.trim() : '';

    if (!name) return Promise.resolve(null);

    var dup = findDuplicateRow(ctx, row, null, name);
    if (dup) {
      showDuplicateFeedback(row, dup, name);
      return Promise.resolve(null);
    }
    clearDuplicateFeedback(row);

    var key = makeLookupKey(name, unit);
    if (!forceRetry && row._lastLookupKey === key && row.getAttribute('data-ingredient-id')) {
      return Promise.resolve(row._cmMeta);
    }
    if (!forceRetry && row._lastLookupKey === key && row._cmLookupLoading) {
      return Promise.resolve(null);
    }

    if (typeof CookMateStorage === 'undefined' || typeof CookMateStorage.lookupIngredient !== 'function') {
      return Promise.resolve(null);
    }

    row._lastLookupKey = key;
    row._cmLookupLoading = true;
    var seq = (row._lookupSeq || 0) + 1;
    row._lookupSeq = seq;
    recalculateAll(ctx);

    return CookMateStorage.lookupIngredient(name, unit, Boolean(forceRetry)).then(function (res) {
      if (row._lookupSeq !== seq) return null;
      row._cmLookupLoading = false;
      var ing = res && res.ingredient ? res.ingredient : null;
      if (ing) {
        var dupAfter = findDuplicateRow(ctx, row, ing.id, ing.name || name);
        if (dupAfter) {
          row.removeAttribute('data-ingredient-id');
          row._cmMeta = null;
          showDuplicateFeedback(row, dupAfter, ing.name || name);
          recalculateAll(ctx);
          return null;
        }
        applyMetaToRow(row, Object.assign({}, ing, {
          nutritionStatus: ing.nutritionStatus || (res && res.lookupStatus) || 'pending_verification',
          errorCode: res && res.errorCode ? res.errorCode : null,
          lookupMessage: res && res.message ? res.message : ''
        }), false);
      } else {
        row.removeAttribute('data-ingredient-id');
        row._cmMeta = {
          ingredientId: null,
          name: name,
          baseUnit: '',
          nutritionStatus: (res && res.lookupStatus) || 'lookup_failed',
          per100: null,
          errorCode: (res && res.errorCode) || null,
          lookupMessage: (res && res.message) || 'Chưa tra cứu được dinh dưỡng'
        };
      }
      recalculateAll(ctx);
      return row._cmMeta;
    }).catch(function (err) {
      if (row._lookupSeq !== seq) return null;
      row._cmLookupLoading = false;
      row.removeAttribute('data-ingredient-id');
      row._cmMeta = {
        ingredientId: null,
        name: name,
        baseUnit: '',
        nutritionStatus: 'api_error',
        per100: null,
        errorCode: (err && err.code) || 'API_ERROR',
        lookupMessage: (err && err.message) || 'Chưa tra cứu được - vẫn gửi được công thức'
      };
      recalculateAll(ctx);
      return null;
    });
  }

  function renderRowFeedback(row, evalResult) {
    var statusLine = row.querySelector('.ingredient-row__status-line');
    var macrosEl = row.querySelector('.ingredient-row__macros');
    var unitWarnEl = row.querySelector('.ingredient-row__unit-warning');
    if (!statusLine || !macrosEl || !unitWarnEl) return;

    var name = evalResult.name;
    var meta = evalResult.meta;
    var unitInfo = evalResult.unitInfo;

    // 1. Status pill
    var pillClass = 'nutr-status-pill--idle';
    var pillHtml = '<i class="fa-solid fa-magnifying-glass"></i> Chưa liên kết dinh dưỡng';
    var hintText = '';

    if (row._cmLookupLoading) {
      pillClass = 'nutr-status-pill--loading';
      pillHtml = '<i class="fa-solid fa-spinner fa-spin"></i> Đang tra cứu...';
      hintText = 'Đang tìm kiếm nguồn dinh dưỡng chuẩn...';
    } else if (!name) {
      pillClass = 'nutr-status-pill--idle';
      pillHtml = '<i class="fa-solid fa-pen"></i> Nhập tên để tra cứu';
    } else if (meta) {
      var st = meta.nutritionStatus || '';
      if (st === 'verified') {
        pillClass = 'nutr-status-pill--found';
        pillHtml = '<i class="fa-solid fa-circle-check"></i> Đã xác thực';
        if (meta.dataSource) hintText = friendlyDataSource(meta.dataSource);
      } else if (st === 'pending_verification') {
        pillClass = 'nutr-status-pill--pending';
        pillHtml = '<i class="fa-solid fa-wand-magic-sparkles"></i> AI gợi ý - Chờ duyệt';
        if (meta.dataSource) hintText = 'Nguồn: ' + friendlyDataSource(meta.dataSource);
      } else if (meta.errorCode === 'NO_RELIABLE_SOURCE') {
        pillClass = 'nutr-status-pill--nosource';
        pillHtml = '<i class="fa-solid fa-circle-question"></i> Chưa có nguồn - thiếu dữ liệu';
        hintText = 'Vẫn gửi được công thức';
      } else if (st === 'api_error' || st === 'lookup_failed' || st === 'pending_lookup' || st === 'rejected') {
        pillClass = 'nutr-status-pill--error';
        pillHtml = '<i class="fa-solid fa-triangle-exclamation"></i> Chưa tra cứu được - vẫn gửi được công thức';
        if (meta.lookupMessage) hintText = meta.lookupMessage;
      }
    } else {
      hintText = 'Nhấn Enter hoặc rời ô để tra cứu';
    }

    statusLine.innerHTML =
      '<span class="nutr-status-pill ' + pillClass + '">' + pillHtml + '</span>' +
      (hintText ? '<span class="nutr-source-hint">' + escapeText(hintText) + '</span>' : '');

    // 2. Unit warning & quick chips active state
    var chips = row.querySelectorAll('.cm-unit-chip');
    for (var c = 0; c < chips.length; c++) {
      var chipU = chips[c].getAttribute('data-unit');
      chips[c].classList.toggle('is-active', unitInfo.status === 'valid' && unitInfo.canonical === chipU);
    }

    var warnMsg = '';
    var fixUnits = [];
    if (name && unitInfo.status === 'unsupported') {
      warnMsg = 'Đơn vị "' + unitInfo.raw + '" chưa hỗ trợ tính dinh dưỡng tự động — hãy dùng g, kg, ml hoặc l.';
      fixUnits = (meta && meta.baseUnit === 'ml') ? ['ml', 'l'] : ['g', 'kg', 'ml', 'l'];
    } else if (name && evalResult.dimMismatch) {
      var expected = meta.baseUnit === 'ml' ? 'ml hoặc l' : 'g hoặc kg';
      warnMsg = 'Đơn vị không khớp loại nguyên liệu (chuẩn ' + meta.baseUnit + ') — hãy chọn ' + expected + '.';
      fixUnits = meta.baseUnit === 'ml' ? ['ml', 'l'] : ['g', 'kg'];
    }

    if (warnMsg) {
      var fixBtns = fixUnits.map(function (fu) {
        return '<button type="button" class="cm-unit-fix-btn" data-fix-unit="' + fu + '">' + fu + '</button>';
      }).join('');
      unitWarnEl.innerHTML =
        '<i class="fa-solid fa-triangle-exclamation"></i> ' +
        '<span>' + escapeText(warnMsg) + '</span>' +
        (fixBtns ? '<span class="cm-unit-fix-group">' + fixBtns + '</span>' : '');
      unitWarnEl.style.display = 'flex';
    } else {
      unitWarnEl.style.display = 'none';
      unitWarnEl.innerHTML = '';
    }

    // 3. Row-level live macros
    if (!name) {
      macrosEl.innerHTML = '';
      return;
    }

    var contribs = evalResult.contribs;
    var macroItems = [
      { key: 'calories', label: 'Calo', unit: ' kcal', dec: 0 },
      { key: 'protein', label: 'Đạm', unit: 'g', dec: 1 },
      { key: 'fat', label: 'Béo', unit: 'g', dec: 1 },
      { key: 'carbs', label: 'Carbs', unit: 'g', dec: 1 },
      { key: 'fiber', label: 'Xơ', unit: 'g', dec: 1 }
    ];

    macrosEl.innerHTML = macroItems.map(function (m) {
      var val = contribs ? contribs[m.key] : null;
      var hasVal = isFiniteNum(val);
      var displayVal = hasVal ? (roundMacro(val, m.dec) + m.unit) : '—';
      return '<span class="row-macro-badge ' + (hasVal ? '' : 'is-missing') + '">' +
        '<span class="row-macro-badge__lbl">' + m.label + ':</span> ' +
        '<strong>' + displayVal + '</strong>' +
      '</span>';
    }).join('');
  }

  function ensureSummaryContainer(ctx) {
    var el = document.getElementById(ctx.summaryId || 'recipeNutritionSummary');
    if (el) return el;
    el = document.createElement('div');
    el.id = ctx.summaryId || 'recipeNutritionSummary';
    el.className = 'recipe-nutrition-summary';
    if (ctx.addBtnEl && ctx.addBtnEl.parentElement) {
      ctx.addBtnEl.parentElement.appendChild(el);
    } else if (ctx.listEl && ctx.listEl.parentElement) {
      ctx.listEl.parentElement.appendChild(el);
    }
    return el;
  }

  function renderSummaryPanel(ctx, summary) {
    var el = ensureSummaryContainer(ctx);
    if (!el) return;

    var statusBadgeHtml = '';
    var noticeHtml = '';
    if (summary.status === 'complete') {
      statusBadgeHtml = '<span class="nutr-status-pill nutr-status-pill--found"><i class="fa-solid fa-circle-check"></i> Đủ dữ liệu chuẩn</span>';
    } else if (summary.status === 'unverified') {
      statusBadgeHtml = '<span class="nutr-status-pill nutr-status-pill--pending"><i class="fa-solid fa-wand-magic-sparkles"></i> Có nguyên liệu AI chờ duyệt</span>';
      noticeHtml = '<div class="recipe-summary-notice recipe-summary-notice--unverified"><i class="fa-solid fa-circle-info"></i> <span>Một số nguyên liệu sử dụng dữ liệu AI gợi ý đang chờ Admin xác thực: ' +
        escapeText(summary.unverifiedNames.join(', ')) + '.</span></div>';
    } else if (summary.status === 'partial') {
      statusBadgeHtml = '<span class="nutr-status-pill nutr-status-pill--pending"><i class="fa-solid fa-circle-half-stroke"></i> Dữ liệu một phần</span>';
      var parts = [];
      if (summary.missingFields.length > 0) {
        parts.push('Thiếu dữ liệu: ' + summary.missingFields.map(function (f) { return NUTRIENT_LABELS[f] || f; }).join(', '));
      }
      if (summary.unsupportedRows.length > 0) {
        parts.push('Đơn vị chưa hỗ trợ quy đổi: ' + summary.unsupportedRows.join(', '));
      }
      if (summary.unlinkedRows.length > 0) {
        parts.push('Chưa liên kết/tra cứu được: ' + summary.unlinkedRows.join(', '));
      }
      noticeHtml = '<div class="recipe-summary-notice recipe-summary-notice--partial"><i class="fa-solid fa-triangle-exclamation"></i> <span>' +
        escapeText(parts.join(' • ')) + '. Bạn vẫn có thể gửi công thức bình thường.</span></div>';
    } else {
      statusBadgeHtml = '<span class="nutr-status-pill nutr-status-pill--nosource"><i class="fa-solid fa-circle-question"></i> Chưa có dữ liệu</span>';
      if (summary.namedRowsCount > 0) {
        noticeHtml = '<div class="recipe-summary-notice recipe-summary-notice--missing"><i class="fa-solid fa-circle-info"></i> <span>Chưa có đủ dữ liệu dinh dưỡng (nhập số lượng, đơn vị g/kg/ml/l và chọn/tra cứu nguyên liệu). Bạn vẫn có thể gửi công thức.</span></div>';
      }
    }

    var cards = [
      { key: 'calories', label: 'Calo', unit: ' kcal', dec: 0 },
      { key: 'protein', label: 'Chất đạm', unit: 'g', dec: 2 },
      { key: 'fat', label: 'Chất béo', unit: 'g', dec: 2 },
      { key: 'carbs', label: 'Tinh bột', unit: 'g', dec: 2 },
      { key: 'fiber', label: 'Chất xơ', unit: 'g', dec: 2 }
    ].map(function (item) {
      var completeVal = summary.perServing[item.key];
      var partialVal = summary.partialPerServing[item.key];
      var valText = '';
      var subText = '';
      var cardClass = 'summary-macro-card';

      if (isFiniteNum(completeVal)) {
        valText = roundMacro(completeVal, item.dec) + item.unit;
      } else if (isFiniteNum(partialVal)) {
        valText = '~' + roundMacro(partialVal, item.dec) + item.unit;
        subText = 'Ước tính một phần';
        cardClass += ' is-partial';
      } else {
        valText = 'Chưa có';
        subText = 'Thiếu dữ liệu';
        cardClass += ' is-missing';
      }

      return '<div class="' + cardClass + '">' +
        '<span class="summary-macro-card__label">' + item.label + '</span>' +
        '<strong class="summary-macro-card__value">' + valText + '</strong>' +
        (subText ? '<span class="summary-macro-card__sub">' + subText + '</span>' : '') +
      '</div>';
    }).join('');

    el.innerHTML =
      '<div class="recipe-nutrition-summary__header">' +
        '<div>' +
          '<h3 class="recipe-nutrition-summary__title"><i class="fa-solid fa-heart-pulse"></i> Ước tính dinh dưỡng trực tiếp</h3>' +
          '<p class="recipe-nutrition-summary__subtitle">Trung bình trên <strong>1 khẩu phần</strong> (chia theo <strong>' + summary.servings + ' người ăn</strong>)</p>' +
        '</div>' +
        statusBadgeHtml +
      '</div>' +
      '<div class="recipe-nutrition-summary__grid">' + cards + '</div>' +
      noticeHtml;
  }

  function recalculateAll(ctx) {
    if (!ctx) return;
    var servingsVal = ctx.servingsEl ? parseInt(ctx.servingsEl.value, 10) : 4;
    var servings = (!isNaN(servingsVal) && servingsVal >= 1) ? servingsVal : 1;

    var rows = getRows(ctx);
    var partialTotals = { calories: 0, protein: 0, fat: 0, carbs: 0, fiber: 0 };
    var partialCounts = { calories: 0, protein: 0, fat: 0, carbs: 0, fiber: 0 };
    var anyRowMissingField = { calories: false, protein: false, fat: false, carbs: false, fiber: false };
    var unverifiedNames = [];
    var unsupportedRows = [];
    var unlinkedRows = [];
    var namedRowsCount = 0;

    rows.forEach(function (row) {
      var nameEl = row.querySelector('.ingredient-name');
      var amtEl = row.querySelector('.ingredient-amount');
      var unitEl = row.querySelector('.ingredient-unit');

      var name = nameEl ? nameEl.value.trim() : '';
      var amount = amtEl ? parsePositiveAmount(amtEl.value) : null;
      var unitInfo = parseUnitInfo(unitEl ? unitEl.value : '');
      var meta = row._cmMeta || null;

      if (name) namedRowsCount += 1;

      var contribs = { calories: null, protein: null, fat: null, carbs: null, fiber: null };
      var dimMismatch = false;

      if (name) {
        var metaValidStatus = meta && (meta.nutritionStatus === 'verified' || meta.nutritionStatus === 'pending_verification');
        if (meta && meta.baseUnit && unitInfo.status === 'valid') {
          var expectedDim = meta.baseUnit === 'ml' ? 'volume' : 'mass';
          if (unitInfo.dim !== expectedDim) {
            dimMismatch = true;
          }
        }

        if (!meta || !metaValidStatus || !meta.per100) {
          unlinkedRows.push(name);
          NUTRIENTS.forEach(function (k) { anyRowMissingField[k] = true; });
        } else if (unitInfo.status !== 'valid' || dimMismatch || amount === null) {
          unsupportedRows.push(name + (unitInfo.raw ? ' (' + unitInfo.raw + ')' : ''));
          NUTRIENTS.forEach(function (k) { anyRowMissingField[k] = true; });
        } else {
          if (meta.nutritionStatus === 'pending_verification' && unverifiedNames.indexOf(meta.name || name) === -1) {
            unverifiedNames.push(meta.name || name);
          }
          var qBase = amount * unitInfo.mult;
          NUTRIENTS.forEach(function (k) {
            var v100 = meta.per100[k];
            if (isFiniteNum(v100)) {
              var contrib = (qBase / 100.0) * Number(v100);
              contribs[k] = contrib;
              partialTotals[k] += contrib;
              partialCounts[k] += 1;
            } else {
              contribs[k] = null;
              anyRowMissingField[k] = true;
            }
          });
        }
      }

      renderRowFeedback(row, {
        name: name,
        amount: amount,
        unitInfo: unitInfo,
        meta: meta,
        dimMismatch: dimMismatch,
        contribs: contribs
      });
    });

    var perServing = {};
    var partialPerServing = {};
    var missingFields = [];

    NUTRIENTS.forEach(function (k) {
      if (partialCounts[k] > 0) {
        partialPerServing[k] = partialTotals[k] / servings;
      } else {
        partialPerServing[k] = null;
      }

      if (namedRowsCount > 0 && !anyRowMissingField[k] && partialCounts[k] > 0) {
        perServing[k] = partialTotals[k] / servings;
      } else {
        perServing[k] = null;
        if (namedRowsCount > 0) missingFields.push(k);
      }
    });

    var anyPartial = NUTRIENTS.some(function (k) { return partialPerServing[k] !== null; });
    var status = 'missing';
    if (!anyPartial) {
      status = 'missing';
    } else if (missingFields.length > 0 || unsupportedRows.length > 0 || unlinkedRows.length > 0) {
      status = 'partial';
    } else if (unverifiedNames.length > 0) {
      status = 'unverified';
    } else {
      status = 'complete';
    }

    renderSummaryPanel(ctx, {
      servings: servings,
      status: status,
      perServing: perServing,
      partialPerServing: partialPerServing,
      missingFields: missingFields,
      unverifiedNames: unverifiedNames,
      unsupportedRows: unsupportedRows,
      unlinkedRows: unlinkedRows,
      namedRowsCount: namedRowsCount
    });
  }

  function bindRow(row, initialMeta) {
    if (!row || !_activeCtx) return;
    var ctx = _activeCtx;
    bindRowStructure(row);

    if (initialMeta && typeof initialMeta === 'object') {
      applyMetaToRow(row, initialMeta, true);
    }

    if (row._cmEventsBound) {
      recalculateAll(ctx);
      return;
    }
    row._cmEventsBound = true;

    var nameInput = row.querySelector('.ingredient-name');
    var toggleBtn = row.querySelector('.cm-ing-toggle-btn');
    var amountInput = row.querySelector('.ingredient-amount');
    var unitInput = row.querySelector('.ingredient-unit');
    var lookupBtn = row.querySelector('.ingredient-lookup-btn');
    var dropdown = row.querySelector('.cm-ing-dropdown');

    function openSuggestions(rawQuery, fetchRemote) {
      closeAllDropdowns(row);
      var q = String(rawQuery || '').trim();
      var localItems = getLocalSuggestions(q, 10);
      if (localItems.length > 0 || !q) {
        renderDropdown(ctx, row, localItems, q, {});
      }
      if (!fetchRemote || !q) return;
      if (typeof CookMateStorage === 'undefined' || typeof CookMateStorage.searchIngredients !== 'function') {
        if (!localItems.length) renderDropdown(ctx, row, [], q, {});
        return;
      }
      var seq = (row._searchSeq || 0) + 1;
      row._searchSeq = seq;
      if (!localItems.length) {
        renderDropdown(ctx, row, [], q, { loading: true });
      }
      CookMateStorage.searchIngredients(q, 12).then(function (data) {
        if (row._searchSeq !== seq) return;
        if (document.activeElement !== nameInput && !row._ddHover) return;
        var remoteItems = (data && data.ingredients) || [];
        renderDropdown(ctx, row, remoteItems.length ? remoteItems : localItems, q, {});
      }).catch(function () {
        if (row._searchSeq !== seq) return;
        if (!localItems.length) {
          renderDropdown(ctx, row, [], q, { error: 'Không tải được gợi ý — bạn vẫn có thể nhập thủ công.' });
        }
      });
    }

    if (toggleBtn && nameInput) {
      toggleBtn.addEventListener('mousedown', function (e) {
        e.preventDefault();
        var isOpen = dropdown && dropdown.style.display === 'block';
        if (isOpen) {
          closeDropdown(row);
        } else {
          nameInput.focus();
          openSuggestions(nameInput.value, Boolean(nameInput.value.trim()));
        }
      });
    }

    if (nameInput) {
      nameInput.addEventListener('focus', function () {
        openSuggestions(nameInput.value, Boolean(nameInput.value.trim()));
      });

      nameInput.addEventListener('input', function () {
        clearDuplicateFeedback(row);
        var val = nameInput.value.trim();
        if (row._cmMeta && normalizeNfc(val) !== normalizeNfc(row._cmMeta.name)) {
          row.removeAttribute('data-ingredient-id');
          row._cmMeta = null;
          row._lastLookupKey = '';
        }
        recalculateAll(ctx);

        clearTimeout(row._searchTimer);
        if (!val) {
          openSuggestions('', false);
          return;
        }
        // Hiển thị ngay kết quả cục bộ (0ms), sau đó đồng bộ thêm từ server
        openSuggestions(val, false);
        row._searchTimer = setTimeout(function () {
          var q = nameInput.value.trim();
          if (!q) {
            openSuggestions('', false);
            return;
          }
          openSuggestions(q, true);
        }, 260);
      });

      nameInput.addEventListener('keydown', function (e) {
        var ddOpen = dropdown && dropdown.style.display === 'block' && row._ddItems && row._ddItems.length > 0;
        if (e.key === 'ArrowDown' && ddOpen) {
          e.preventDefault();
          row._ddActiveIdx = (row._ddActiveIdx + 1) % row._ddItems.length;
          updateDropdownHighlight(row);
        } else if (e.key === 'ArrowUp' && ddOpen) {
          e.preventDefault();
          row._ddActiveIdx = row._ddActiveIdx <= 0 ? (row._ddItems.length - 1) : (row._ddActiveIdx - 1);
          updateDropdownHighlight(row);
        } else if (e.key === 'Escape') {
          closeDropdown(row);
        } else if (e.key === 'Enter') {
          e.preventDefault();
          if (ddOpen && row._ddActiveIdx >= 0 && row._ddItems[row._ddActiveIdx]) {
            selectDropdownItem(ctx, row, row._ddItems[row._ddActiveIdx]);
          } else {
            closeDropdown(row);
            triggerLookupForRow(ctx, row, false);
          }
        }
      });

      nameInput.addEventListener('blur', function () {
        clearTimeout(row._blurTimer);
        row._blurTimer = setTimeout(function () {
          if (row._selectingDropdown) {
            row._selectingDropdown = false;
            return;
          }
          closeDropdown(row);
          var val = nameInput.value.trim();
          if (val.length >= 2 && !row.getAttribute('data-ingredient-id')) {
            triggerLookupForRow(ctx, row, false);
          } else if (val) {
            var dup = findDuplicateRow(ctx, row, row.getAttribute('data-ingredient-id'), val);
            if (dup) showDuplicateFeedback(row, dup, val);
          }
        }, 180);
      });
    }

    if (dropdown) {
      dropdown.addEventListener('mouseenter', function () { row._ddHover = true; });
      dropdown.addEventListener('mouseleave', function () { row._ddHover = false; });
      dropdown.addEventListener('mousedown', function (e) {
        e.preventDefault();
        row._selectingDropdown = true;
        var itemBtn = e.target.closest('.cm-ing-dropdown__item');
        if (itemBtn) {
          var idx = parseInt(itemBtn.getAttribute('data-dd-idx'), 10);
          if (!isNaN(idx) && row._ddItems && row._ddItems[idx]) {
            selectDropdownItem(ctx, row, row._ddItems[idx]);
          }
          row._selectingDropdown = false;
          return;
        }
        var footerBtn = e.target.closest('[data-dd-lookup="1"]');
        if (footerBtn) {
          closeDropdown(row);
          triggerLookupForRow(ctx, row, true);
          row._selectingDropdown = false;
        }
      });
    }

    if (amountInput) {
      amountInput.addEventListener('input', function () { recalculateAll(ctx); });
      amountInput.addEventListener('change', function () { recalculateAll(ctx); });
    }

    if (unitInput) {
      unitInput.addEventListener('input', function () { recalculateAll(ctx); });
      unitInput.addEventListener('change', function () { recalculateAll(ctx); });
    }

    if (lookupBtn) {
      lookupBtn.addEventListener('click', function () {
        if (!nameInput || !nameInput.value.trim()) {
          if (nameInput) nameInput.focus();
          return;
        }
        closeDropdown(row);
        triggerLookupForRow(ctx, row, true);
      });
    }

    row.addEventListener('click', function (e) {
      var chip = e.target.closest('.cm-unit-chip, .cm-unit-fix-btn');
      if (chip && unitInput) {
        var u = chip.getAttribute('data-unit') || chip.getAttribute('data-fix-unit') || '';
        if (u) {
          unitInput.value = u;
          recalculateAll(ctx);
        }
      }
    });

    recalculateAll(ctx);
  }

  function init(config) {
    config = config || {};
    ensureUnitDatalist();

    var formEl = typeof config.formSelector === 'string' ? document.querySelector(config.formSelector) : config.formEl;
    var listEl = typeof config.listSelector === 'string' ? document.querySelector(config.listSelector) : config.listEl;
    var servingsEl = typeof config.servingsSelector === 'string' ? document.querySelector(config.servingsSelector) : config.servingsEl;
    var addBtnEl = typeof config.addBtnSelector === 'string' ? document.querySelector(config.addBtnSelector) : config.addBtnEl;

    if (!listEl) return null;

    var ctx = {
      formEl: formEl,
      listEl: listEl,
      servingsEl: servingsEl,
      addBtnEl: addBtnEl,
      summaryId: config.summaryId || 'recipeNutritionSummary'
    };
    _activeCtx = ctx;

    if (servingsEl && !servingsEl._cmServingsBound) {
      servingsEl._cmServingsBound = true;
      servingsEl.addEventListener('input', function () { recalculateAll(ctx); });
      servingsEl.addEventListener('change', function () { recalculateAll(ctx); });
    }

    if (!_docClickBound && typeof document !== 'undefined') {
      _docClickBound = true;
      document.addEventListener('click', function (e) {
        if (!e.target.closest('.ingredient-name-wrap')) {
          closeAllDropdowns(null);
        }
      });
    }

    getRows(ctx).forEach(function (row) {
      bindRow(row);
    });
    recalculateAll(ctx);
    return ctx;
  }

  function collectIngredients(listSelector) {
    var listEl = listSelector ? document.querySelector(listSelector) : (_activeCtx ? _activeCtx.listEl : null);
    if (!listEl) return [];
    var rows = Array.prototype.slice.call(listEl.querySelectorAll('.ingredient-row, .ing-item-row'));
    var out = [];
    rows.forEach(function (row) {
      var nameEl = row.querySelector('.ingredient-name') || row.querySelector('.ing-name');
      var amtEl = row.querySelector('.ingredient-amount') || row.querySelector('.ing-amt');
      var unitEl = row.querySelector('.ingredient-unit') || row.querySelector('.ing-unit');

      var name = nameEl ? nameEl.value.trim() : '';
      if (!name) return;

      var rawId = row.getAttribute('data-ingredient-id');
      var ingredientId = (rawId && isFiniteNum(rawId) && Number(rawId) > 0) ? Math.floor(Number(rawId)) : null;

      var rawAmt = amtEl ? amtEl.value.trim() : '';
      var amount = '';
      if (rawAmt !== '') {
        var parsed = parseFloat(rawAmt.replace(',', '.'));
        amount = (!isNaN(parsed) && isFinite(parsed)) ? parsed : '';
      }

      var unit = unitEl ? unitEl.value.trim() : '';
      out.push({
        ingredientId: ingredientId,
        name: name,
        amount: amount,
        unit: unit
      });
    });
    return out;
  }

  function validateNoDuplicates(listSelector) {
    var ctx = _activeCtx;
    var listEl = listSelector ? document.querySelector(listSelector) : (ctx ? ctx.listEl : null);
    if (!listEl) return true;
    var rows = Array.prototype.slice.call(listEl.querySelectorAll('.ingredient-row'));
    var seenIds = {};
    var seenNames = {};
    for (var i = 0; i < rows.length; i++) {
      var row = rows[i];
      var nameEl = row.querySelector('.ingredient-name');
      var name = nameEl ? nameEl.value.trim() : '';
      if (!name) continue;
      var id = row.getAttribute('data-ingredient-id');
      var normName = normalizeAscii(name);
      if ((id && seenIds[id]) || (normName && seenNames[normName])) {
        var existingRow = (id && seenIds[id]) || seenNames[normName];
        showDuplicateFeedback(row, existingRow, name);
        row.scrollIntoView({ behavior: 'smooth', block: 'center' });
        return false;
      }
      if (id) seenIds[id] = row;
      if (normName) seenNames[normName] = row;
    }
    return true;
  }

  global.CookMateNutritionForm = {
    init: init,
    bindRow: bindRow,
    recalculate: function () { recalculateAll(_activeCtx); },
    collectIngredients: collectIngredients,
    validateNoDuplicates: validateNoDuplicates,
    triggerLookupForRow: function (row, forceRetry) { return triggerLookupForRow(_activeCtx, row, forceRetry); }
  };
})(window);
