// ===================================================================
// CookMate - Navigation, Header & Footer Rendering
// ===================================================================

var Navigation = {
  currentPage: '',
  _initialized: false,
  _liquidAnim: null,
  _liquidTargetLink: null,
  _liquidBound: false,
  _spaBound: false,
  _spaNavSeq: 0,
  _spaAbortController: null,
  _spaCleanups: [],
  _spaTimers: [],
  _spaCache: {},

  getShellBase: function () {
    if (typeof window !== 'undefined' && window.location &&
        (window.location.protocol === 'http:' || window.location.protocol === 'https:')) {
      return '/';
    }
    return typeof getBasePath === 'function' ? getBasePath() : './';
  },

  init: function () {
    if (this._initialized && document.getElementById('mainNav')) {
      this.highlightCurrentNav({ animateLiquid: true });
      if (typeof updateFavoriteBadge === 'function') updateFavoriteBadge();
      this.ensureChefBotLoaded();
      return;
    }
    this._initialized = true;
    this.renderHeader();
    this.renderFooter();
    this.setupMobileMenu();
    this.setupHeaderSearch();
    this.setupDelegatedNavActions();
    this.updateAuthArea();
    this.highlightCurrentNav({ animateLiquid: false });
    this.initLiquidNavPill();
    this.initPublicSpa();
    updateFavoriteBadge();

    this.ensureChefBotLoaded();
    this.captureInitialPageListeners();
  },

  captureInitialPageListeners: function () {
    if (this._initialCaptureDone || !this.isPublicSpaEnabled()) return;
    this._initialCaptureDone = true;
    var self = this;
    var origDocAdd = document.addEventListener;
    var origWinAdd = window.addEventListener;
    var active = true;

    document.addEventListener = function (evt, fn, opts) {
      origDocAdd.call(document, evt, fn, opts);
      if (active && evt !== 'DOMContentLoaded' && typeof fn === 'function') {
        self._spaCleanups.push(function () {
          document.removeEventListener(evt, fn, opts);
        });
      }
    };

    window.addEventListener = function (evt, fn, opts) {
      origWinAdd.call(window, evt, fn, opts);
      if (active && evt !== 'DOMContentLoaded' && typeof fn === 'function') {
        self._spaCleanups.push(function () {
          window.removeEventListener(evt, fn, opts);
        });
      }
    };

    var restore = function () {
      if (!active) return;
      active = false;
      document.addEventListener = origDocAdd;
      window.addEventListener = origWinAdd;
    };

    // Chạy ngay sau các microtask ready.then() của script trang đầu tiên, trước mọi script bất đồng bộ (như chatbot.js)
    Promise.resolve().then(function () {
      return Promise.resolve();
    }).then(restore);
  },

  ensureChefBotLoaded: function () {
    if (typeof window !== 'undefined' && typeof window.CookMateChefBot !== 'undefined') {
      if (typeof window.CookMateChefBot.init === 'function') {
        window.CookMateChefBot.init();
      }
      return;
    }
    if (typeof document === 'undefined' || !document.body) return;
    if (document.getElementById('cmChefBotScript')) return;
    var base = this.getShellBase();
    var botScript = document.createElement('script');
    botScript.id = 'cmChefBotScript';
    botScript.src = base + 'assets/js/chatbot.js';
    document.body.appendChild(botScript);
  },

  setupDelegatedNavActions: function () {
    if (this._delegatedBound || typeof document === 'undefined') return;
    this._delegatedBound = true;
    var self = this;
    document.addEventListener('click', function (e) {
      var el = e.target && e.target.closest ? e.target.closest('[data-nav-action]') : null;
      if (!el) return;
      var act = el.getAttribute('data-nav-action');
      if (act === 'guard-create-recipe') {
        self.guardCreateRecipe(e);
      } else if (act === 'open-change-password') {
        self.openChangePasswordModal(e);
      }
    });
  },

  // ---------------------------------------------------------------
  // Guard access to create recipe for guests
  // ---------------------------------------------------------------
  guardCreateRecipe: function (e) {
    if (typeof CookMateStorage !== 'undefined' && !CookMateStorage.isLoggedIn()) {
      if (e) {
        e.preventDefault();
        e.stopPropagation();
      }
      if (typeof CookMateUI !== 'undefined') {
        CookMateUI.showToast('Vui lòng đăng nhập để bắt đầu đăng công thức món ăn của bạn!', 'info');
      }
      var base = this.getShellBase();
      setTimeout(function () {
        window.location.href = base + 'pages/auth/login.html?redirect=' + encodeURIComponent('pages/account/recipe-form.html');
      }, 400);
      return false;
    }
    return true;
  },

  // ---------------------------------------------------------------
  // Header HTML
  // ---------------------------------------------------------------
  getHeaderHTML: function () {
    var base = this.getShellBase();
    return '' +
      '<div class="header-inner container">' +
        '<button class="menu-toggle" id="menuToggle" aria-label="Mở menu" aria-expanded="false">' +
          '<span class="hamburger-line"></span>' +
          '<span class="hamburger-line"></span>' +
          '<span class="hamburger-line"></span>' +
        '</button>' +

        '<a href="' + base + 'index.html" class="logo">' +
          '<div class="logo-icon">' +
            '<i class="fa-solid fa-utensils"></i>' +
          '</div>' +
          '<div class="logo-text">' +
            '<span class="logo-name">Cook<span class="logo-accent">Mate</span></span>' +
            '<span class="logo-tagline">Chuẩn định lượng • Trọn dinh dưỡng</span>' +
          '</div>' +
        '</a>' +

        '<nav class="main-nav" id="mainNav">' +
          '<a href="' + base + 'index.html" class="nav-link" data-page="home">' +
            '<i class="fa-solid fa-house"></i> Trang chủ</a>' +
          '<a href="' + base + 'pages/recipes.html" class="nav-link" data-page="recipes">' +
            '<i class="fa-solid fa-compass"></i> Khám phá</a>' +
          '<a href="' + base + 'pages/account/recipe-form.html" class="nav-link" data-page="recipe-form" data-nav-action="guard-create-recipe">' +
            '<i class="fa-solid fa-circle-plus"></i> Đăng công thức</a>' +
          '<a href="' + base + 'pages/account/favorites.html" class="nav-link" data-page="favorites">' +
            '<i class="fa-solid fa-heart"></i> Yêu thích</a>' +
        '</nav>' +

        '<div class="header-actions">' +
          '<form class="header-search" id="headerSearchForm" role="search" aria-label="Tìm kiếm nhanh công thức">' +
            '<input type="text" class="header-search__input" placeholder="Tìm món, nguyên liệu..." id="headerSearchInput" aria-label="Tìm kiếm nhanh" autocomplete="off" aria-autocomplete="list" aria-controls="headerSearchSuggest">' +
            '<button type="submit" class="header-search__btn" id="headerSearchBtn" title="Tìm kiếm" aria-label="Thực hiện tìm kiếm">' +
              '<i class="fa-solid fa-magnifying-glass" aria-hidden="true"></i>' +
            '</button>' +
          '</form>' +

          '<a href="' + base + 'pages/account/favorites.html" class="btn-icon header-fav-btn" title="Yêu thích" aria-label="Món yêu thích">' +
            '<i class="fa-solid fa-heart"></i>' +
            '<span class="fav-badge" id="favCountBadge" style="display:none">0</span>' +
          '</a>' +

          '<div class="auth-area" id="authArea"></div>' +
        '</div>' +
      '</div>';
  },

  // ---------------------------------------------------------------
  // Mobile Nav HTML (Rendered directly into body to avoid backdrop-filter trapping)
  // ---------------------------------------------------------------
  getMobileNavHTML: function () {
    var base = this.getShellBase();
    var favCount = 0;
    if (typeof CookMateStorage !== 'undefined') {
      favCount = CookMateStorage.getFavorites().length;
    }

    return '' +
      '<div class="mobile-nav" id="mobileNav" role="dialog" aria-modal="true" aria-label="Menu điều hướng di động">' +
        '<div class="mobile-nav__header">' +
          '<a href="' + base + 'index.html" class="mobile-nav__brand">' +
            '<div class="mobile-nav__brand-icon">' +
              '<i class="fa-solid fa-utensils"></i>' +
            '</div>' +
            '<span class="mobile-nav__brand-name">Cook<span class="mobile-nav__brand-accent">Mate</span></span>' +
          '</a>' +
          '<button type="button" class="mobile-nav__close" id="mobileNavClose" aria-label="Đóng menu">' +
            '<i class="fa-solid fa-xmark"></i>' +
          '</button>' +
        '</div>' +

        '<div class="mobile-nav__body">' +
          // Nhóm 1: Khám phá ẩm thực
          '<div class="mobile-nav__section">' +
            '<div class="mobile-nav__section-title">Khám phá</div>' +
            '<nav class="mobile-nav__menu" aria-label="Khám phá">' +
              '<a href="' + base + 'index.html" class="mobile-nav__link" data-page="home">' +
                '<i class="fa-solid fa-house"></i> <span>Trang chủ</span></a>' +
              '<a href="' + base + 'pages/recipes.html" class="mobile-nav__link" data-page="recipes">' +
                '<i class="fa-solid fa-book-open"></i> <span>Tất cả công thức</span></a>' +
              '<a href="' + base + 'pages/categories.html" class="mobile-nav__link" data-page="categories">' +
                '<i class="fa-solid fa-layer-group"></i> <span>Danh mục món ăn</span></a>' +
              '<a href="' + base + 'pages/new-recipes.html" class="mobile-nav__link" data-page="new-recipes">' +
                '<i class="fa-solid fa-clock"></i> <span>Công thức mới nhất</span></a>' +
              '<a href="' + base + 'pages/featured-recipes.html" class="mobile-nav__link" data-page="featured">' +
                '<i class="fa-solid fa-fire"></i> <span>Công thức nổi bật</span></a>' +
              '<a href="' + base + 'pages/holiday-recipes.html" class="mobile-nav__link" data-page="holiday">' +
                '<i class="fa-solid fa-calendar-days"></i> <span>Món theo dịp lễ</span></a>' +
              '<a href="' + base + 'pages/search.html" class="mobile-nav__link" data-page="search">' +
                '<i class="fa-solid fa-magnifying-glass"></i> <span>Tìm kiếm công thức</span></a>' +
            '</nav>' +
          '</div>' +

          // Nhóm 2: Cá nhân & Đăng bài
          '<div class="mobile-nav__section">' +
            '<div class="mobile-nav__section-title">Cá nhân & Đăng bài</div>' +
            '<nav class="mobile-nav__menu" aria-label="Cá nhân">' +
              '<a href="' + base + 'pages/account/recipe-form.html" class="mobile-nav__link" data-page="recipe-form" data-nav-action="guard-create-recipe">' +
                '<i class="fa-solid fa-circle-plus"></i> <span>Đăng công thức mới</span></a>' +
              '<a href="' + base + 'pages/account/favorites.html" class="mobile-nav__link" data-page="favorites">' +
                '<i class="fa-solid fa-heart"></i> <span>Món ăn yêu thích</span>' +
                '<span class="mobile-nav__badge" id="mobileFavBadge"' + (favCount > 0 ? '' : ' style="display:none"') + '>' + favCount + '</span>' +
              '</a>' +
              '<a href="' + base + 'pages/account/my-recipes.html" class="mobile-nav__link" data-page="my-recipes">' +
                '<i class="fa-solid fa-book"></i> <span>Công thức của tôi</span></a>' +
            '</nav>' +
          '</div>' +

          // Nhóm 3: Tài khoản (Nạp động qua updateAuthArea)
          '<div class="mobile-nav__section mobile-nav__section--auth">' +
            '<div class="mobile-nav__section-title">Tài khoản</div>' +
            '<div class="mobile-nav__auth" id="mobileAuthArea"></div>' +
          '</div>' +
        '</div>' +

        '<div class="mobile-nav__footer">' +
          '<p class="mobile-nav__footer-text">CookMate • Chuẩn định lượng, trọn dinh dưỡng</p>' +
        '</div>' +
      '</div>' +
      '<div class="mobile-nav-overlay" id="mobileNavOverlay" aria-hidden="true"></div>';
  },

  // ---------------------------------------------------------------
  // Footer HTML (Cấu trúc mới: 4 khu vực chuẩn + Minh họa Bát phở Hà Nội, loại bỏ 100% link tài khoản trùng Header)
  // ---------------------------------------------------------------
  getFooterHTML: function () {
    var base = this.getShellBase();
    return '' +
      '<div class="container">' +
        '<div class="footer-grid">' +

          '<!-- Khu vực A: Thương hiệu CookMate -->' +
          '<div class="footer-brand">' +
            '<div class="logo">' +
              '<div class="logo-icon"><i class="fa-solid fa-utensils"></i></div>' +
              '<div class="logo-text">' +
                '<span class="logo-name">Cook<span class="logo-accent">Mate</span></span>' +
              '</div>' +
            '</div>' +
            '<p class="footer-desc">' +
              'CookMate là nền tảng chia sẻ và khám phá công thức nấu ăn với tính năng tự động co giãn khẩu phần ' +
              'và ước tính dinh dưỡng, giúp bạn nấu ăn chuẩn định lượng, trọn vị mỗi ngày.' +
            '</p>' +
            '<div class="footer-contact-info">' +
              '<span class="footer-contact-item"><i class="fa-regular fa-envelope"></i> hotro@cookmate.vn</span>' +
              '<span class="footer-contact-item"><i class="fa-solid fa-location-dot"></i> Hà Nội, Việt Nam</span>' +
            '</div>' +
          '</div>' +

          '<!-- Khu vực B: Khám phá công thức -->' +
          '<div class="footer-links">' +
            '<h4 class="footer-heading">Khám phá</h4>' +
            '<a href="' + base + 'pages/recipes.html">Khám phá công thức</a>' +
            '<a href="' + base + 'pages/categories.html">Danh mục món ăn</a>' +
            '<a href="' + base + 'pages/recipes.html?filter=featured">Công thức nổi bật</a>' +
            '<a href="' + base + 'pages/holiday-recipes.html">Món theo dịp lễ</a>' +
          '</div>' +

          '<!-- Khu vực C: Về CookMate -->' +
          '<div class="footer-links">' +
            '<h4 class="footer-heading">Về CookMate</h4>' +
            '<a href="' + base + 'pages/recipes.html?view=about">Giới thiệu nền tảng</a>' +
            '<a href="' + base + 'pages/recipes.html?view=faq">Câu hỏi thường gặp</a>' +
            '<a href="' + base + 'pages/recipes.html?view=feedback">Góp ý & Báo lỗi</a>' +
          '</div>' +

          '<!-- Khu vực D: Thông tin -->' +
          '<div class="footer-links">' +
            '<h4 class="footer-heading">Thông tin</h4>' +
            '<a href="' + base + 'pages/recipes.html?view=terms">Điều khoản sử dụng</a>' +
            '<a href="' + base + 'pages/recipes.html?view=privacy">Chính sách bảo mật</a>' +
            '<a href="' + base + 'pages/recipes.html?view=nutrition">Thông tin dinh dưỡng</a>' +
          '</div>' +

          '<!-- Khu vực E: Điểm nhấn Minh họa Bát phở Hà Nội (Brand Illustration) -->' +
          '<div class="footer-brand-art">' +
            '<div class="footer-pho-wrapper">' +
              '<img src="' + base + 'assets/images/hanoi-pho-art.svg" alt="Minh họa Bát phở Hà Nội CookMate" class="footer-pho-img" loading="lazy">' +
              '<div class="footer-pho-caption">' +
                '<span class="footer-pho-title"><i class="fa-solid fa-bowl-rice"></i> Phở Hà Nội</span>' +
                '<span class="footer-pho-subtitle">Tinh hoa ẩm thực Việt</span>' +
              '</div>' +
            '</div>' +
          '</div>' +

        '</div>' +

        '<div class="footer-bottom">' +
          '<p>&copy; 2026 CookMate. Nền tảng chia sẻ công thức nấu ăn — Chuẩn định lượng, trọn dinh dưỡng.</p>' +
          '<div class="footer-bottom-badges">' +
            '<span class="footer-badge-tag"><i class="fa-solid fa-heart text-primary"></i> Lan tỏa đam mê bếp Việt</span>' +
          '</div>' +
        '</div>' +
      '</div>';
  },

  // ---------------------------------------------------------------
  // Render header and footer into DOM
  // ---------------------------------------------------------------
  renderHeader: function () {
    var header = document.getElementById('siteHeader');
    if (header) header.innerHTML = this.getHeaderHTML();
    this.renderMobileNav();
  },

  renderMobileNav: function () {
    var existingNav = document.getElementById('mobileNav');
    if (existingNav) existingNav.remove();
    var existingOverlay = document.getElementById('mobileNavOverlay');
    if (existingOverlay) existingOverlay.remove();

    var temp = document.createElement('div');
    temp.innerHTML = this.getMobileNavHTML();
    while (temp.firstChild) {
      document.body.appendChild(temp.firstChild);
    }
  },

  renderFooter: function () {
    var footer = document.getElementById('siteFooter');
    if (footer) footer.innerHTML = this.getFooterHTML();
  },

  // ---------------------------------------------------------------
  // Mobile menu interactions
  // ---------------------------------------------------------------
  setupMobileMenu: function () {
    var toggle = document.getElementById('menuToggle');
    var nav = document.getElementById('mobileNav');
    var overlay = document.getElementById('mobileNavOverlay');
    var close = document.getElementById('mobileNavClose');

    if (!toggle || !nav) return;

    var openMenu = function (e) {
      if (e) {
        e.preventDefault();
        e.stopPropagation();
      }
      nav.classList.add('is-open', 'active');
      if (overlay) overlay.classList.add('is-visible', 'active');
      toggle.setAttribute('aria-expanded', 'true');
      document.body.style.overflow = 'hidden';
      document.documentElement.style.overflow = 'hidden';
    };

    var closeMenu = function (e) {
      if (e && e.stopPropagation) {
        e.stopPropagation();
      }
      nav.classList.remove('is-open', 'active');
      if (overlay) overlay.classList.remove('is-visible', 'active');
      toggle.setAttribute('aria-expanded', 'false');
      document.body.style.overflow = '';
      document.documentElement.style.overflow = '';
    };

    toggle.onclick = openMenu;
    if (close) close.onclick = closeMenu;
    if (overlay) overlay.onclick = closeMenu;

    // Phím Escape để đóng menu
    document.onkeydown = function (e) {
      if (e.key === 'Escape' && nav.classList.contains('is-open')) {
        closeMenu(e);
      }
    };

    // Bắt sự kiện click vào bất kỳ liên kết/nút bấm nào bên trong drawer (trừ nút close)
    nav.onclick = function (e) {
      var target = e.target.closest('a, button');
      if (target && target.id !== 'mobileNavClose') {
        closeMenu(e);
      }
    };
  },

  // ---------------------------------------------------------------
  // Auth area (logged-in / guest state)
  // ---------------------------------------------------------------
  updateAuthArea: function () {
    var authArea = document.getElementById('authArea');
    var mobileAuthArea = document.getElementById('mobileAuthArea');
    var base = this.getShellBase();
    var user = CookMateStorage.getCurrentUser();

    var desktopHtml, mobileHtml;

    if (user) {
      // --- Desktop Logged-in state ---
      desktopHtml = '' +
        '<div class="user-menu">' +
          '<button class="user-menu__trigger" id="userMenuTrigger">' +
            '<div class="user-avatar">' + (user.name ? user.name.charAt(0).toUpperCase() : 'U') + '</div>' +
            '<span class="user-name">' + escapeHtml(user.name) + '</span>' +
            '<i class="fa-solid fa-chevron-down"></i>' +
          '</button>' +
          '<div class="user-menu__dropdown" id="userDropdown">' +
            '<div class="user-menu__user-info">' +
              '<span class="user-menu__user-name">' + escapeHtml(user.name) + '</span>' +
              (user.email ? '<span class="user-menu__user-email">' + escapeHtml(user.email) + '</span>' : '') +
            '</div>' +
            '<a href="' + base + 'pages/account/profile.html" class="user-menu__item">' +
              '<i class="fa-solid fa-user"></i> Hồ sơ cá nhân</a>' +
            '<a href="' + base + 'pages/account/my-recipes.html" class="user-menu__item">' +
              '<i class="fa-solid fa-book"></i> Công thức của tôi</a>' +
            '<a href="' + base + 'pages/account/favorites.html" class="user-menu__item">' +
              '<i class="fa-solid fa-heart"></i> Yêu thích</a>' +
            '<a href="' + base + 'pages/account/recipe-form.html" class="user-menu__item">' +
              '<i class="fa-solid fa-plus"></i> Đăng công thức</a>' +
            '<button type="button" class="user-menu__item" id="userMenuChangePasswordBtn" data-nav-action="open-change-password">' +
              '<i class="fa-solid fa-lock"></i> Đổi mật khẩu</button>' +
            (user.role === 'admin'
              ? '<hr class="user-menu__divider">' +
                '<a href="' + base + 'pages/admin/index.html" class="user-menu__item user-menu__item--admin">' +
                  '<i class="fa-solid fa-gear"></i> Quản trị</a>'
              : '') +
            '<hr class="user-menu__divider">' +
            '<button class="user-menu__item user-menu__item--logout" data-action="logout">' +
              '<i class="fa-solid fa-right-from-bracket"></i> Đăng xuất</button>' +
          '</div>' +
        '</div>';

      // --- Mobile Logged-in state ---
      mobileHtml = '' +
        '<div class="mobile-user-card">' +
          '<div class="mobile-user-avatar">' + (user.name ? user.name.charAt(0).toUpperCase() : 'U') + '</div>' +
          '<div class="mobile-user-info">' +
            '<strong class="mobile-user-name">' + escapeHtml(user.name) + '</strong>' +
            (user.email ? '<span class="mobile-user-role">' + escapeHtml(user.email) + '</span>' : '') +
            '<span class="mobile-user-role">' + (user.role === 'admin' ? '<i class="fa-solid fa-shield-halved"></i> Quản trị viên' : '<i class="fa-solid fa-user"></i> Thành viên') + '</span>' +
          '</div>' +
        '</div>' +
        '<nav class="mobile-nav__menu" aria-label="Tài khoản cá nhân">' +
          '<a href="' + base + 'pages/account/profile.html" class="mobile-nav__link" data-page="profile">' +
            '<i class="fa-solid fa-id-card"></i> <span>Hồ sơ cá nhân</span></a>' +
          '<a href="' + base + 'pages/account/favorites.html" class="mobile-nav__link" data-page="favorites">' +
            '<i class="fa-solid fa-heart"></i> <span>Món ăn yêu thích</span></a>' +
          '<a href="' + base + 'pages/account/my-recipes.html" class="mobile-nav__link" data-page="my-recipes">' +
            '<i class="fa-solid fa-book"></i> <span>Công thức của tôi</span></a>' +
          '<a href="' + base + 'pages/account/recipe-form.html" class="mobile-nav__link" data-page="recipe-form">' +
            '<i class="fa-solid fa-circle-plus"></i> <span>Đăng công thức mới</span></a>' +
          '<button type="button" class="mobile-nav__link" id="mobileChangePasswordBtn" data-nav-action="open-change-password">' +
            '<i class="fa-solid fa-lock"></i> <span>Đổi mật khẩu</span></button>' +
          (user.role === 'admin'
            ? '<a href="' + base + 'pages/admin/index.html" class="mobile-nav__link mobile-nav__link--admin" data-page="admin">' +
                '<i class="fa-solid fa-gear"></i> <span>Trang Quản trị</span></a>'
            : '') +
          '<button type="button" class="mobile-nav__link mobile-nav__link--logout" data-action="logout">' +
            '<i class="fa-solid fa-right-from-bracket"></i> <span>Đăng xuất</span></button>' +
        '</nav>';

    } else {
      // --- Desktop Guest state ---
      desktopHtml = '' +
        '<a href="' + base + 'pages/auth/login.html" class="btn btn-ghost btn-sm">Đăng nhập</a>' +
        '<a href="' + base + 'pages/auth/register.html" class="btn btn-primary btn-sm">Đăng ký</a>';

      // --- Mobile Guest state ---
      mobileHtml = '' +
        '<div class="mobile-guest-card">' +
          '<div class="mobile-guest-header">' +
            '<i class="fa-regular fa-circle-user"></i>' +
            '<div>' +
              '<strong>Chào mừng bạn!</strong>' +
              '<p class="mobile-guest-desc">Đăng nhập để lưu công thức yêu thích và chia sẻ món ngon.</p>' +
            '</div>' +
          '</div>' +
          '<div class="mobile-guest-actions">' +
            '<a href="' + base + 'pages/auth/login.html" class="btn btn-secondary btn-sm mobile-auth-btn">' +
              '<i class="fa-solid fa-right-to-bracket"></i> Đăng nhập</a>' +
            '<a href="' + base + 'pages/auth/register.html" class="btn btn-primary btn-sm mobile-auth-btn">' +
              '<i class="fa-solid fa-user-plus"></i> Đăng ký</a>' +
          '</div>' +
        '</div>';
    }

    if (authArea) authArea.innerHTML = desktopHtml;
    if (mobileAuthArea) mobileAuthArea.innerHTML = mobileHtml;

    // Setup user dropdown toggle for desktop
    var trigger = document.getElementById('userMenuTrigger');
    var dropdown = document.getElementById('userDropdown');
    if (trigger && dropdown) {
      trigger.onclick = function (e) {
        e.stopPropagation();
        dropdown.classList.toggle('is-open');
      };
      document.onclick = function () {
        dropdown.classList.remove('is-open');
      };
    }
  },

  // ---------------------------------------------------------------
  // Highlight current navigation link (exact page match to prevent multiple active items)
  // ---------------------------------------------------------------
  highlightCurrentNav: function (opts) {
    var pathname = window.location.pathname.replace(/\\/g, '/');
    var filename = pathname.substring(pathname.lastIndexOf('/') + 1).toLowerCase() || 'index.html';
    if (!filename || filename === '') filename = 'index.html';

    var currentPage = '';
    if (filename === 'index.html' || pathname.endsWith('/')) {
      currentPage = 'home';
    } else if (filename === 'recipes.html') {
      currentPage = 'recipes';
    } else if (filename === 'categories.html') {
      currentPage = 'categories';
    } else if (filename === 'new-recipes.html') {
      currentPage = 'new-recipes';
    } else if (filename === 'featured-recipes.html') {
      currentPage = 'featured';
    } else if (filename === 'holiday-recipes.html') {
      currentPage = 'holiday';
    } else if (filename === 'search.html') {
      currentPage = 'search';
    } else if (filename === 'favorites.html') {
      currentPage = 'favorites';
    } else if (filename === 'profile.html') {
      currentPage = 'profile';
    } else if (filename === 'my-recipes.html') {
      currentPage = 'my-recipes';
    } else if (filename === 'recipe-form.html') {
      currentPage = 'recipe-form';
    } else if (filename === 'admin' || pathname.includes('/admin/')) {
      currentPage = 'admin';
    }

    this.currentPage = currentPage;
    var activeDesktopLink = null;
    var links = document.querySelectorAll('[data-page]');
    links.forEach(function (link) {
      var page = link.getAttribute('data-page');
      if (currentPage && page === currentPage) {
        link.classList.add('active');
        link.setAttribute('aria-current', 'page');
        if (link.classList.contains('nav-link')) {
          activeDesktopLink = link;
        }
      } else {
        link.classList.remove('active');
        link.removeAttribute('aria-current');
      }
    });

    if (document.getElementById('navLiquidPill')) {
      var shouldAnimate = !opts || opts.animateLiquid !== false;
      this.moveLiquidPill(activeDesktopLink, shouldAnimate);
    }
  },

  // ---------------------------------------------------------------
  // Liquid Droplet Active Indicator on Desktop Main Nav
  // ---------------------------------------------------------------
  initLiquidNavPill: function () {
    var nav = document.getElementById('mainNav');
    if (!nav) return;

    var pill = document.getElementById('navLiquidPill');
    if (!pill) {
      pill = document.createElement('span');
      pill.id = 'navLiquidPill';
      pill.className = 'nav-liquid-pill';
      pill.setAttribute('aria-hidden', 'true');
      nav.insertBefore(pill, nav.firstChild);
    }
    nav.classList.add('has-liquid-pill');

    var self = this;
    var syncNoAnim = function () {
      var activeLink = nav.querySelector('.nav-link.active');
      self.moveLiquidPill(activeLink, false);
    };

    requestAnimationFrame(syncNoAnim);
    if (document.fonts && document.fonts.ready && typeof document.fonts.ready.then === 'function') {
      document.fonts.ready.then(syncNoAnim);
    }

    if (!this._liquidBound) {
      this._liquidBound = true;
      var resizeTimer = null;
      window.addEventListener('resize', function () {
        if (resizeTimer) clearTimeout(resizeTimer);
        resizeTimer = setTimeout(syncNoAnim, 60);
      });
      if (typeof ResizeObserver === 'function') {
        try {
          var ro = new ResizeObserver(function () {
            if (self._liquidAnim && self._liquidAnim.playState === 'running') return;
            syncNoAnim();
          });
          ro.observe(nav);
          this._liquidResizeObserver = ro;
        } catch (e) {}
      }
    }
  },

  moveLiquidPill: function (targetLink, animate) {
    var nav = document.getElementById('mainNav');
    var pill = document.getElementById('navLiquidPill');
    if (!nav || !pill) return;

    var navRect = nav.getBoundingClientRect();
    if (!targetLink || navRect.width === 0) {
      if (this._liquidAnim) {
        try { this._liquidAnim.cancel(); } catch (e) {}
        this._liquidAnim = null;
      }
      this._liquidTargetLink = null;
      pill.classList.remove('is-visible');
      return;
    }

    var targetRect = targetLink.getBoundingClientRect();
    if (targetRect.width === 0) {
      this._liquidTargetLink = null;
      pill.classList.remove('is-visible');
      return;
    }

    // Giữ nguyên hiệu ứng giọt nước đang chạy nếu đã trượt tới đúng tab đích (tránh khựng khi fetch SPA xong giữa chừng)
    if (animate && this._liquidTargetLink === targetLink && this._liquidAnim && this._liquidAnim.playState === 'running') {
      return;
    }

    var borderLeft = nav.clientLeft || 0;
    var toLeft = Math.round((targetRect.left - navRect.left - borderLeft) * 10) / 10;
    var toWidth = Math.round(targetRect.width * 10) / 10;

    var wasVisible = pill.classList.contains('is-visible');
    var currentRect = pill.getBoundingClientRect();
    var fromLeft = wasVisible && currentRect.width > 0
      ? Math.round((currentRect.left - navRect.left - borderLeft) * 10) / 10
      : toLeft;
    var fromWidth = wasVisible && currentRect.width > 0
      ? Math.round(currentRect.width * 10) / 10
      : toWidth;

    if (this._liquidAnim) {
      try { this._liquidAnim.cancel(); } catch (e) {}
      this._liquidAnim = null;
    }

    this._liquidTargetLink = targetLink;
    pill.style.left = toLeft + 'px';
    pill.style.width = toWidth + 'px';
    pill.classList.add('is-visible');

    var reducedMotion = typeof window.matchMedia === 'function' &&
      window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    var delta = toLeft - fromLeft;
    var shouldMorph = Boolean(animate && wasVisible && !reducedMotion && Math.abs(delta) > 2 && typeof pill.animate === 'function');

    if (!shouldMorph) return;

    var movingRight = delta > 0;
    var spanLeft = Math.min(fromLeft, toLeft);
    var spanRight = Math.max(fromLeft + fromWidth, toLeft + toWidth);
    var maxSpan = spanRight - spanLeft;
    var stretchWidth = Math.min(maxSpan, Math.max(fromWidth, toWidth) + Math.abs(delta) * 0.68);
    var stretchLeft = movingRight
      ? Math.min(toLeft, fromLeft + delta * 0.2)
      : Math.max(toLeft, fromLeft + fromWidth - stretchWidth - Math.abs(delta) * 0.08);
    var overshoot = movingRight ? 3.5 : -3.5;
    var rebound = movingRight ? -1 : 1;

    var anim = pill.animate([
      {
        left: fromLeft + 'px',
        width: fromWidth + 'px',
        transform: 'scaleY(1)',
        borderRadius: '999px'
      },
      {
        left: Math.round(stretchLeft * 10) / 10 + 'px',
        width: Math.round(stretchWidth * 10) / 10 + 'px',
        transform: 'scaleY(0.76)',
        borderRadius: '999px',
        offset: 0.34
      },
      {
        left: Math.round((toLeft + overshoot) * 10) / 10 + 'px',
        width: Math.round(Math.max(28, toWidth * 0.92) * 10) / 10 + 'px',
        transform: 'scaleY(1.10)',
        borderRadius: '999px',
        offset: 0.68
      },
      {
        left: Math.round((toLeft + rebound) * 10) / 10 + 'px',
        width: Math.round((toWidth * 1.02) * 10) / 10 + 'px',
        transform: 'scaleY(0.97)',
        borderRadius: '999px',
        offset: 0.86
      },
      {
        left: toLeft + 'px',
        width: toWidth + 'px',
        transform: 'scaleY(1)',
        borderRadius: '999px'
      }
    ], {
      duration: 500,
      easing: 'cubic-bezier(0.22, 1, 0.36, 1)',
      fill: 'none'
    });

    this._liquidAnim = anim;
    var self = this;
    anim.onfinish = function () {
      if (self._liquidAnim === anim) self._liquidAnim = null;
    };
    anim.oncancel = function () {
      if (self._liquidAnim === anim) self._liquidAnim = null;
    };
  },

  // ---------------------------------------------------------------
  // Seamless Public SPA Navigation (No Full-Page Flash / Header Reload)
  // ---------------------------------------------------------------
  isPublicSpaEnabled: function () {
    if (typeof window === 'undefined' || !window.location) return false;
    if (window.location.protocol !== 'http:' && window.location.protocol !== 'https:') return false;
    var path = (window.location.pathname || '').replace(/\\/g, '/');
    if (path.indexOf('/pages/admin/') !== -1 || path.indexOf('/pages/auth/') !== -1) return false;
    return Boolean(document.getElementById('siteHeader') && document.querySelector('main'));
  },

  resolvePublicSpaUrl: function (href, linkEl) {
    if (!this.isPublicSpaEnabled() || !href) return null;
    if (linkEl && (linkEl.getAttribute('target') === '_blank' || linkEl.hasAttribute('download') || linkEl.hasAttribute('data-no-spa'))) {
      return null;
    }
    var trimmed = String(href).trim();
    if (!trimmed || trimmed.charAt(0) === '#' ||
        /^(javascript:|mailto:|tel:)/i.test(trimmed)) {
      return null;
    }

    var PUBLIC_SPA_PATHS = {
      '/': true,
      '/index.html': true,
      '/pages/recipes.html': true,
      '/pages/categories.html': true,
      '/pages/new-recipes.html': true,
      '/pages/featured-recipes.html': true,
      '/pages/holiday-recipes.html': true,
      '/pages/search.html': true,
      '/pages/recipe-detail.html': true,
      '/pages/account/favorites.html': true,
      '/pages/account/my-recipes.html': true,
      '/pages/account/profile.html': true,
      '/pages/account/recipe-form.html': true
    };

    try {
      var resolved = new URL(trimmed, window.location.href);
      if (resolved.origin !== window.location.origin) return null;
      var normPath = resolved.pathname.replace(/\\/g, '/');
      if (!PUBLIC_SPA_PATHS[normPath]) return null;
      return normPath + (resolved.search || '') + (resolved.hash || '');
    } catch (e) {
      return null;
    }
  },

  prefetchPublicPage: function (url) {
    if (!url) return;
    var cacheKey = url.split('#')[0];
    var cached = this._spaCache[cacheKey];
    if (cached && (Date.now() - cached.ts) < 60000) return;
    var self = this;
    fetch(cacheKey, { credentials: 'same-origin' })
      .then(function (res) { return res.ok ? res.text() : null; })
      .then(function (html) {
        if (html) {
          self._spaCache[cacheKey] = { html: html, ts: Date.now() };
        }
      })
      .catch(function () {});
  },

  initPublicSpa: function () {
    if (this._spaBound || !this.isPublicSpaEnabled()) return;
    this._spaBound = true;
    var self = this;

    // Prefetch các mục menu chính khi rê chuột để chuyển trang tức thì (~0ms)
    var mainNav = document.getElementById('mainNav');
    if (mainNav) {
      mainNav.addEventListener('pointerenter', function (e) {
        var link = e.target && e.target.closest ? e.target.closest('.nav-link') : null;
        if (!link) return;
        var targetUrl = self.resolvePublicSpaUrl(link.getAttribute('href'), link);
        if (targetUrl) self.prefetchPublicPage(targetUrl);
      }, true);
    }

    // Bắt click các liên kết nội bộ public (chạy sau guardCreateRecipe)
    document.addEventListener('click', function (e) {
      if (e.defaultPrevented || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey || e.button !== 0) return;
      var link = e.target && e.target.closest ? e.target.closest('a') : null;
      if (!link) return;

      var targetUrl = self.resolvePublicSpaUrl(link.getAttribute('href'), link);
      if (!targetUrl) return;

      var currentFull = window.location.pathname.replace(/\\/g, '/') + (window.location.search || '');
      var targetBase = targetUrl.split('#')[0];
      var normCurrent = currentFull === '/' ? '/index.html' : currentFull;
      var normTarget = targetBase === '/' ? '/index.html' : targetBase;

      if (normCurrent === normTarget && targetUrl.indexOf('#') === -1) {
        e.preventDefault();
        window.scrollTo({ top: 0, behavior: 'smooth' });
        return;
      }

      e.preventDefault();

      // Đóng dropdown tài khoản hoặc menu di động nếu đang mở
      var dropdown = document.getElementById('userDropdown');
      if (dropdown) dropdown.classList.remove('is-open');

      // Xác định hướng trượt mượt theo thứ tự tab trên thanh menu chính
      var direction = 'fade';
      var navLinks = Array.prototype.slice.call(document.querySelectorAll('#mainNav .nav-link'));
      var fromIdx = navLinks.findIndex(function (l) { return l.classList.contains('active'); });
      var toLink = link.classList.contains('nav-link') ? link : null;
      if (!toLink) {
        var targetPageKey = self.getPageKeyFromPathname(targetBase.split('?')[0]);
        toLink = navLinks.find(function (l) { return l.getAttribute('data-page') === targetPageKey; }) || null;
      }
      var toIdx = toLink ? navLinks.indexOf(toLink) : -1;
      if (fromIdx >= 0 && toIdx >= 0 && fromIdx !== toIdx) {
        direction = toIdx > fromIdx ? 'right' : 'left';
      }

      // Phản hồi tức thì: cho hiệu ứng giọt nước lướt sang tab mới ngay lập tức (0ms)
      if (toLink) {
        navLinks.forEach(function (l) {
          l.classList.toggle('active', l === toLink);
          if (l === toLink) l.setAttribute('aria-current', 'page');
          else l.removeAttribute('aria-current');
        });
        self.moveLiquidPill(toLink, true);
      }

      self.navigateTo(targetUrl, { pushToHistory: true, direction: direction });
    });

    // Hỗ trợ nút Back / Forward trình duyệt mượt mà
    window.addEventListener('popstate', function () {
      if (!self.isPublicSpaEnabled()) return;
      var relUrl = window.location.pathname.replace(/\\/g, '/') + (window.location.search || '') + (window.location.hash || '');
      self.navigateTo(relUrl, { pushToHistory: false, direction: 'fade' });
    });
  },

  getPageKeyFromPathname: function (pathname) {
    var clean = String(pathname || '').replace(/\\/g, '/');
    var file = clean.substring(clean.lastIndexOf('/') + 1).toLowerCase() || 'index.html';
    if (file === 'index.html' || clean.endsWith('/')) return 'home';
    if (file === 'recipes.html') return 'recipes';
    if (file === 'categories.html') return 'categories';
    if (file === 'new-recipes.html') return 'new-recipes';
    if (file === 'featured-recipes.html') return 'featured';
    if (file === 'holiday-recipes.html') return 'holiday';
    if (file === 'search.html') return 'search';
    if (file === 'favorites.html') return 'favorites';
    if (file === 'profile.html') return 'profile';
    if (file === 'my-recipes.html') return 'my-recipes';
    if (file === 'recipe-form.html') return 'recipe-form';
    return '';
  },

  cleanupPublicPage: function () {
    if (typeof CookMateUI !== 'undefined' && CookMateUI._activeEscHandler) {
      try { document.removeEventListener('keydown', CookMateUI._activeEscHandler); } catch (e) {}
      CookMateUI._activeEscHandler = null;
    }

    var cmModal = document.getElementById('cookmate-modal');
    if (cmModal) cmModal.remove();

    var dynModals = document.getElementById('publicDynamicModals');
    document.querySelectorAll('.modal, .modal-overlay').forEach(function (node) {
      if (node.id === 'mobileNav' || node.id === 'mobileNavOverlay') return;
      if (node.closest('main')) return;
      if (dynModals && dynModals.contains(node)) return;
      node.remove();
    });
    if (dynModals) dynModals.innerHTML = '';

    if (Array.isArray(this._spaCleanups) && this._spaCleanups.length) {
      this._spaCleanups.forEach(function (fn) {
        try { if (typeof fn === 'function') fn(); } catch (e) {}
      });
      this._spaCleanups = [];
    }

    if (Array.isArray(this._spaTimers) && this._spaTimers.length) {
      this._spaTimers.forEach(function (t) {
        try {
          if (t.type === 'interval') clearInterval(t.id);
          else clearTimeout(t.id);
        } catch (e) {}
      });
      this._spaTimers = [];
    }

    var mobileNav = document.getElementById('mobileNav');
    var mobileOpen = mobileNav && mobileNav.classList.contains('is-open');
    var mandatoryOverlay = document.getElementById('mandatoryPasswordChangeOverlay');
    if (!mobileOpen && !mandatoryOverlay) {
      document.body.style.overflow = '';
      document.documentElement.style.overflow = '';
    }
  },

  syncPublicDynamicStyles: function (doc) {
    var headStyles = doc.head ? doc.head.querySelectorAll('style') : [];
    var cssText = Array.prototype.map.call(headStyles, function (el) {
      return el.textContent || '';
    }).join('\n').trim();

    var styleEl = document.getElementById('publicDynamicPageStyles');
    if (cssText) {
      if (!styleEl) {
        styleEl = document.createElement('style');
        styleEl.id = 'publicDynamicPageStyles';
        document.head.appendChild(styleEl);
      }
      styleEl.textContent = cssText;
    } else if (styleEl) {
      styleEl.textContent = '';
    }
  },

  executePublicPageScripts: function (doc) {
    var self = this;
    var activeNonceEl = document.querySelector('script[nonce]');
    var activeNonce = activeNonceEl ? (activeNonceEl.nonce || activeNonceEl.getAttribute('nonce') || '') : '';
    var scripts = doc.body ? doc.body.querySelectorAll('script:not([src])') : [];
    if (!scripts.length) return;

    var origDocAdd = document.addEventListener;
    var origWinAdd = window.addEventListener;
    var origSetTimeout = window.setTimeout;
    var origSetInterval = window.setInterval;

    window._cmPublicDomQueue = [];

    document.addEventListener = function (evt, fn, opts) {
      if (evt === 'DOMContentLoaded') {
        if (typeof fn === 'function') {
          window._cmPublicDomQueue.push(fn);
        }
        return;
      }
      origDocAdd.call(document, evt, fn, opts);
      if (typeof fn === 'function') {
        self._spaCleanups.push(function () {
          document.removeEventListener(evt, fn, opts);
        });
      }
    };

    window.addEventListener = function (evt, fn, opts) {
      origWinAdd.call(window, evt, fn, opts);
      if (typeof fn === 'function') {
        self._spaCleanups.push(function () {
          window.removeEventListener(evt, fn, opts);
        });
      }
    };

    window.setTimeout = function () {
      var id = origSetTimeout.apply(window, arguments);
      self._spaTimers.push({ type: 'timeout', id: id });
      return id;
    };

    window.setInterval = function () {
      var id = origSetInterval.apply(window, arguments);
      self._spaTimers.push({ type: 'interval', id: id });
      return id;
    };

    try {
      scripts.forEach(function (s) {
        var code = s.textContent.trim();
        if (!code) return;
        try {
          var scriptEl = document.createElement('script');
          if (activeNonce) {
            scriptEl.setAttribute('nonce', activeNonce);
          }
          scriptEl.textContent = code;
          document.body.appendChild(scriptEl);
          scriptEl.remove();
        } catch (e) {
          console.error('Error executing public SPA script:', e);
        }
      });

      var queue = Array.isArray(window._cmPublicDomQueue) ? window._cmPublicDomQueue.slice() : [];
      queue.forEach(function (cb) {
        try {
          cb.call(document);
        } catch (e) {
          console.error('Public SPA init error:', e);
        }
      });
    } finally {
      document.addEventListener = origDocAdd;
      window.addEventListener = origWinAdd;
      window.setTimeout = origSetTimeout;
      window.setInterval = origSetInterval;
      delete window._cmPublicDomQueue;
    }
  },

  navigateTo: async function (url, opts) {
    if (!this.isPublicSpaEnabled()) {
      window.location.href = url;
      return;
    }

    var pushToHistory = !opts || opts.pushToHistory !== false;
    var direction = (opts && opts.direction) || 'fade';
    var navSeq = ++this._spaNavSeq;
    if (this._spaAbortController) {
      try { this._spaAbortController.abort(); } catch (e) {}
    }
    var controller = typeof AbortController === 'function' ? new AbortController() : null;
    this._spaAbortController = controller;

    var self = this;
    var hashIdx = url.indexOf('#');
    var fetchUrl = hashIdx >= 0 ? url.slice(0, hashIdx) : url;
    var hashPart = hashIdx >= 0 ? url.slice(hashIdx + 1) : '';

    try {
      var html = null;
      var cached = this._spaCache[fetchUrl];
      if (cached && (Date.now() - cached.ts) < 60000) {
        html = cached.html;
      } else {
        var fetchOpts = controller
          ? { signal: controller.signal, credentials: 'same-origin' }
          : { credentials: 'same-origin' };
        var res = await fetch(fetchUrl, fetchOpts);
        if (!res.ok) throw new Error('HTTP ' + res.status);
        html = await res.text();
        this._spaCache[fetchUrl] = { html: html, ts: Date.now() };
      }

      if (navSeq !== self._spaNavSeq) return;

      var parser = new DOMParser();
      var doc = parser.parseFromString(html, 'text/html');
      var newMain = doc.querySelector('main');
      var curMain = document.querySelector('main');
      if (!newMain || !curMain) {
        window.location.href = url;
        return;
      }

      // 1. Dọn sạch listener/timer/modal trang cũ
      self.cleanupPublicPage();

      // 2. Đồng bộ <style> nội tuyến trong <head> (VD: autocomplete của recipes.html / search.html)
      self.syncPublicDynamicStyles(doc);

      // 3. Cập nhật title, data-page & URL trước khi nạp DOM và chạy script để getBasePath/URLSearchParams chuẩn xác
      if (doc.title) {
        document.title = doc.title;
      }
      if (doc.body && doc.body.dataset && doc.body.dataset.page) {
        document.body.dataset.page = doc.body.dataset.page;
      } else {
        delete document.body.dataset.page;
      }
      if (pushToHistory) {
        history.pushState({ publicSpa: true, url: url }, '', url);
      }

      // 4. Thay nội dung <main> tại chỗ với hiệu ứng lướt nhẹ (không chớp trắng, không mất Header/Footer/ChefBot)
      curMain.classList.remove('cm-spa-enter-right', 'cm-spa-enter-left', 'cm-spa-enter-fade');
      curMain.className = newMain.className || '';
      var newStyleAttr = newMain.getAttribute('style');
      if (newStyleAttr) curMain.setAttribute('style', newStyleAttr);
      else curMain.removeAttribute('style');
      curMain.innerHTML = newMain.innerHTML;

      // 5. Đồng bộ modal ngoài <main> (VD: #deleteModal ở my-recipes.html)
      var dynModals = document.getElementById('publicDynamicModals');
      if (!dynModals) {
        dynModals = document.createElement('div');
        dynModals.id = 'publicDynamicModals';
        document.body.appendChild(dynModals);
      }
      dynModals.innerHTML = '';
      doc.querySelectorAll('.modal, .modal-overlay').forEach(function (m) {
        if (m.closest('main')) return;
        if (m.parentElement && m.parentElement.closest('.modal, .modal-overlay')) return;
        dynModals.appendChild(m.cloneNode(true));
      });

      // 6. Đồng bộ active state + hiệu ứng giọt nước (kể cả khi Back/Forward)
      self.highlightCurrentNav({ animateLiquid: true });

      // 7. Chạy script trang đích với CSP nonce
      self.executePublicPageScripts(doc);

      // 8. Áp dụng hiệu ứng vào trang mượt (tôn trọng prefers-reduced-motion qua CSS)
      var animClass = direction === 'right'
        ? 'cm-spa-enter-right'
        : (direction === 'left' ? 'cm-spa-enter-left' : 'cm-spa-enter-fade');
      void curMain.offsetWidth;
      curMain.classList.add(animClass);
      curMain.addEventListener('animationend', function onEnd() {
        curMain.classList.remove('cm-spa-enter-right', 'cm-spa-enter-left', 'cm-spa-enter-fade');
        curMain.removeEventListener('animationend', onEnd);
      });

      if (typeof updateFavoriteBadge === 'function') {
        updateFavoriteBadge();
      }

      if (hashPart) {
        var anchor = document.getElementById(hashPart);
        if (anchor && typeof anchor.scrollIntoView === 'function') {
          anchor.scrollIntoView({ behavior: 'smooth' });
        } else {
          window.scrollTo(0, 0);
        }
      } else {
        window.scrollTo(0, 0);
      }
    } catch (err) {
      if ((err && err.name === 'AbortError') || navSeq !== self._spaNavSeq) {
        return;
      }
      console.warn('Public SPA navigation fallback:', err);
      window.location.href = url;
    } finally {
      if (self._spaAbortController === controller) {
        self._spaAbortController = null;
      }
    }
  },

  // ---------------------------------------------------------------
  // Change Password Modal (Opened from Desktop Avatar Dropdown & Mobile Drawer)
  // ---------------------------------------------------------------
  openChangePasswordModal: function (e) {
    if (e) {
      e.preventDefault();
      e.stopPropagation();
    }

    var dropdown = document.getElementById('userDropdown');
    if (dropdown) dropdown.classList.remove('is-open');

    var mobileNav = document.getElementById('mobileNav');
    var mobileOverlay = document.getElementById('mobileNavOverlay');
    var menuToggle = document.getElementById('menuToggle');
    if (mobileNav && mobileNav.classList.contains('is-open')) {
      mobileNav.classList.remove('is-open', 'active');
      if (mobileOverlay) mobileOverlay.classList.remove('is-visible', 'active');
      if (menuToggle) menuToggle.setAttribute('aria-expanded', 'false');
      document.body.style.overflow = '';
      document.documentElement.style.overflow = '';
    }

    if (typeof CookMateUI === 'undefined' || typeof CookMateUI.showModal !== 'function') return;

    var formHtml = '' +
      '<form id="changePasswordForm" class="cp-form" novalidate>' +
        '<div class="cp-field">' +
          '<label for="cpCurrentPassword" class="cp-label">Mật khẩu hiện tại</label>' +
          '<div class="cp-input-wrap">' +
            '<input type="password" id="cpCurrentPassword" class="form-input cp-input" placeholder="Nhập mật khẩu hiện tại" autocomplete="current-password" required>' +
            '<button type="button" class="cp-toggle-btn" data-target="cpCurrentPassword" aria-label="Hiện mật khẩu">' +
              '<i class="fa-regular fa-eye"></i>' +
            '</button>' +
          '</div>' +
        '</div>' +
        '<div class="cp-field">' +
          '<label for="cpNewPassword" class="cp-label">Mật khẩu mới</label>' +
          '<div class="cp-input-wrap">' +
            '<input type="password" id="cpNewPassword" class="form-input cp-input" placeholder="Tối thiểu 8 ký tự" autocomplete="new-password" required>' +
            '<button type="button" class="cp-toggle-btn" data-target="cpNewPassword" aria-label="Hiện mật khẩu">' +
              '<i class="fa-regular fa-eye"></i>' +
            '</button>' +
          '</div>' +
        '</div>' +
        '<div class="cp-field">' +
          '<label for="cpConfirmPassword" class="cp-label">Xác nhận mật khẩu mới</label>' +
          '<div class="cp-input-wrap">' +
            '<input type="password" id="cpConfirmPassword" class="form-input cp-input" placeholder="Nhập lại mật khẩu mới" autocomplete="new-password" required>' +
            '<button type="button" class="cp-toggle-btn" data-target="cpConfirmPassword" aria-label="Hiện mật khẩu">' +
              '<i class="fa-regular fa-eye"></i>' +
            '</button>' +
          '</div>' +
        '</div>' +
        '<div class="auth-error-msg form-error cp-error-box" id="changePasswordError" role="alert"></div>' +
      '</form>';

    var footerHtml = '' +
      '<button type="button" class="btn btn-secondary" id="cpCancelBtn">Hủy</button>' +
      '<button type="submit" form="changePasswordForm" class="btn btn-primary" id="cpSubmitBtn">Cập nhật mật khẩu</button>';

    var modalRef = CookMateUI.showModal({
      title: 'Đổi mật khẩu',
      subtitle: 'Bảo vệ tài khoản bằng mật khẩu mới.',
      content: formHtml,
      footer: footerHtml,
      size: 'medium'
    });

    var modalEl = modalRef.modal;
    var form = modalEl.querySelector('#changePasswordForm');
    var curInput = modalEl.querySelector('#cpCurrentPassword');
    var newInput = modalEl.querySelector('#cpNewPassword');
    var confInput = modalEl.querySelector('#cpConfirmPassword');
    var errBox = modalEl.querySelector('#changePasswordError');
    var cancelBtn = modalEl.querySelector('#cpCancelBtn');
    var submitBtn = modalEl.querySelector('#cpSubmitBtn');

    if (cancelBtn) {
      cancelBtn.addEventListener('click', function () {
        modalRef.close();
      });
    }

    modalEl.querySelectorAll('.cp-toggle-btn').forEach(function (btn) {
      btn.addEventListener('click', function (ev) {
        ev.preventDefault();
        var targetId = btn.getAttribute('data-target');
        var targetInput = targetId ? modalEl.querySelector('#' + targetId) : btn.parentElement.querySelector('input');
        if (!targetInput) return;
        var isMasked = targetInput.type === 'password';
        targetInput.type = isMasked ? 'text' : 'password';
        var icon = btn.querySelector('i');
        if (icon) {
          icon.className = isMasked ? 'fa-regular fa-eye-slash' : 'fa-regular fa-eye';
        }
        btn.setAttribute('aria-label', isMasked ? 'Ẩn mật khẩu' : 'Hiện mật khẩu');
      });
    });

    function clearErrors() {
      [curInput, newInput, confInput].forEach(function (inp) {
        if (inp) inp.classList.remove('input-error');
      });
      if (errBox) {
        errBox.textContent = '';
        errBox.classList.remove('is-visible');
        errBox.style.display = 'none';
      }
    }

    function showError(msg, badInput) {
      if (badInput) badInput.classList.add('input-error');
      if (errBox) {
        errBox.textContent = msg;
        errBox.classList.add('is-visible');
        errBox.style.display = 'block';
      }
    }

    if (form) {
      form.addEventListener('submit', function (ev) {
        ev.preventDefault();
        clearErrors();

        var curVal = curInput ? curInput.value : '';
        var newVal = newInput ? newInput.value : '';
        var confVal = confInput ? confInput.value : '';

        if (!curVal || !curVal.trim()) {
          showError('Vui lòng nhập mật khẩu hiện tại.', curInput);
          return;
        }
        if (!newVal || !newVal.trim()) {
          showError('Vui lòng nhập mật khẩu mới.', newInput);
          return;
        }
        if (!confVal || !confVal.trim()) {
          showError('Vui lòng xác nhận mật khẩu mới.', confInput);
          return;
        }
        if (newVal.length < 8) {
          showError('Mật khẩu mới phải có ít nhất 8 ký tự.', newInput);
          return;
        }
        if (newVal !== confVal) {
          showError('Mật khẩu xác nhận không khớp.', confInput);
          return;
        }
        if (newVal === curVal) {
          showError('Mật khẩu mới phải khác mật khẩu hiện tại.', newInput);
          return;
        }

        if (submitBtn) {
          submitBtn.disabled = true;
          submitBtn.innerHTML = '<i class="fa-solid fa-spinner fa-spin"></i> <span>Đang cập nhật...</span>';
        }

        CookMateStorage.changePassword(curVal, newVal, confVal).then(function () {
          modalRef.close();
          CookMateUI.showToast('Đổi mật khẩu thành công!', 'success');
        }).catch(function (err) {
          if (submitBtn) {
            submitBtn.disabled = false;
            submitBtn.innerHTML = 'Cập nhật mật khẩu';
          }
          var msg = (err && err.message) || 'Không thể đổi mật khẩu. Vui lòng thử lại.';
          showError(msg, /hiện tại/i.test(msg) ? curInput : newInput);
          CookMateUI.showToast(msg, 'error');
        });
      });
    }
  },

  // ---------------------------------------------------------------
  // Header search (Bilingual redirect + debounced DB autocomplete)
  // ---------------------------------------------------------------
  setupHeaderSearch: function () {
    var input = document.getElementById('headerSearchInput');
    if (!input || input.dataset.hsBound) return;
    input.dataset.hsBound = '1';
    var self = this;
    var base = this.getShellBase();
    var wrapper = input.closest('.header-search');
    var submitBtn = document.getElementById('headerSearchBtn');
    var cache = {};
    var dropdown = null;
    var activeIdx = -1;
    var items = [];

    function goSearchUrl(url) {
      if (self.isPublicSpaEnabled && self.isPublicSpaEnabled()) {
        self.navigateTo(url, { pushToHistory: true, direction: 'fade' });
      } else {
        window.location.href = url;
      }
    }

    function executeHeaderSearch() {
      var q = input.value.trim();
      if (!q) {
        input.focus();
        return;
      }
      hideDropdown();
      goSearchUrl(base + 'pages/search.html?q=' + encodeURIComponent(q));
    }

    if (wrapper) {
      wrapper.style.position = 'relative';
      wrapper.addEventListener('submit', function (ev) {
        ev.preventDefault();
        if (dropdown && !dropdown.hidden && activeIdx >= 0 && items[activeIdx]) {
          selectSuggestion(items[activeIdx]);
          return;
        }
        executeHeaderSearch();
      });
      dropdown = document.createElement('div');
      dropdown.id = 'headerSearchSuggest';
      dropdown.className = 'cm-header-suggest';
      dropdown.setAttribute('role', 'listbox');
      dropdown.hidden = true;
      dropdown.style.cssText =
        'position:absolute;top:calc(100% + 6px);right:0;min-width:270px;max-width:min(360px, 90vw);max-height:300px;overflow-y:auto;' +
        'background:#fff;border:1px solid #E7E5E4;border-radius:12px;box-shadow:0 12px 28px rgba(41,37,36,0.14);' +
        'padding:6px;z-index:1200;';
      wrapper.appendChild(dropdown);
    } else if (submitBtn) {
      submitBtn.addEventListener('click', function (ev) {
        ev.preventDefault();
        executeHeaderSearch();
      });
    }

    function hideDropdown() {
      if (dropdown) {
        dropdown.hidden = true;
        dropdown.innerHTML = '';
      }
      items = [];
      activeIdx = -1;
    }

    function selectSuggestion(item) {
      if (!item) return;
      hideDropdown();
      if (item.type === 'recipe' && item.id) {
        goSearchUrl(base + 'pages/recipe-detail.html?id=' + encodeURIComponent(item.id));
      } else {
        var term = item.viName || item.label || input.value.trim();
        goSearchUrl(base + 'pages/search.html?q=' + encodeURIComponent(term));
      }
    }

    function renderDropdown(list) {
      if (!dropdown) return;
      items = Array.isArray(list) ? list : [];
      activeIdx = -1;
      if (!items.length) {
        hideDropdown();
        return;
      }
      dropdown.innerHTML = items.map(function (it, idx) {
        var badge = it.type === 'ingredient' ? 'Nguyên liệu' : 'Món ăn';
        var sub = it.enName ? ' <span style="color:#78716C;font-weight:400;">(' + escapeHtml(it.enName) + ')</span>' : '';
        return '<button type="button" data-hs-idx="' + idx + '" role="option" aria-selected="false" ' +
          'style="display:flex;align-items:center;justify-content:space-between;gap:8px;width:100%;padding:8px 10px;' +
          'border:none;border-radius:8px;background:transparent;text-align:left;cursor:pointer;font-size:13px;color:#292524;">' +
          '<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:600;">' +
            escapeHtml(it.viName || it.label || '') + sub +
          '</span>' +
          '<span style="font-size:11px;color:#78716C;background:#F5F5F4;padding:2px 7px;border-radius:999px;flex-shrink:0;">' + badge + '</span>' +
        '</button>';
      }).join('');
      dropdown.hidden = false;
      dropdown.querySelectorAll('[data-hs-idx]').forEach(function (btn) {
        btn.addEventListener('mousedown', function (ev) {
          ev.preventDefault();
          var chosen = items[Number(btn.getAttribute('data-hs-idx'))];
          selectSuggestion(chosen);
        });
      });
    }

    var fetchSuggestions = typeof debounce === 'function' ? debounce(function (raw) {
      var q = String(raw || '').trim();
      if (!q || typeof CookMateStorage === 'undefined' || typeof CookMateStorage.autocompleteSearch !== 'function') {
        hideDropdown();
        return;
      }
      var key = q.toLowerCase();
      if (cache[key]) {
        renderDropdown(cache[key]);
        return;
      }
      CookMateStorage.autocompleteSearch(q, 8).then(function (data) {
        var list = (data && data.suggestions) || [];
        cache[key] = list;
        if (input.value.trim().toLowerCase() === key) {
          renderDropdown(list);
        }
      }).catch(function () {
        hideDropdown();
      });
    }, 300) : null;

    input.addEventListener('input', function () {
      if (!input.value.trim()) {
        hideDropdown();
        return;
      }
      if (fetchSuggestions) fetchSuggestions(input.value);
    });

    input.addEventListener('keydown', function (e) {
      if (dropdown && !dropdown.hidden && items.length) {
        if (e.key === 'ArrowDown') {
          e.preventDefault();
          activeIdx = (activeIdx + 1) % items.length;
        } else if (e.key === 'ArrowUp') {
          e.preventDefault();
          activeIdx = (activeIdx - 1 + items.length) % items.length;
        } else if (e.key === 'Escape') {
          hideDropdown();
          return;
        }
        dropdown.querySelectorAll('[data-hs-idx]').forEach(function (btn, idx) {
          var isAct = idx === activeIdx;
          btn.style.background = isAct ? '#FFF7ED' : 'transparent';
          btn.setAttribute('aria-selected', isAct ? 'true' : 'false');
        });
        if (e.key === 'Enter' && activeIdx >= 0 && items[activeIdx]) {
          e.preventDefault();
          selectSuggestion(items[activeIdx]);
          return;
        }
      }
      if (e.key === 'Enter') {
        e.preventDefault();
        if (input.value.trim()) {
          executeHeaderSearch();
        }
      }
    });

    document.addEventListener('click', function (ev) {
      if (wrapper && !wrapper.contains(ev.target)) {
        hideDropdown();
      }
    });
  }
};

// ===================================================================
// Global logout handler (Works cleanly in both main window & Website Preview iframe)
// ===================================================================
function handleLogout() {
  var isInsideIframe = window.self !== window.top;

  // Đăng xuất thực sự khỏi phiên server (kể cả khi bấm từ menu tài khoản trong khung xem website)
  var logoutPromise = (typeof CookMateStorage !== 'undefined' && typeof CookMateStorage.logout === 'function')
    ? CookMateStorage.logout()
    : Promise.resolve();

  try {
    sessionStorage.removeItem('cookmate_sidebar_closed');
    sessionStorage.removeItem('cookmate_sidebar_collapsed');
    sessionStorage.removeItem('cookmate_sidebar_scroll');
  } catch (e) {}

  if (typeof CookMateUI !== 'undefined') {
    CookMateUI.showToast('Đã đăng xuất thành công', 'success');
  }

  var targetUrl = (typeof getBasePath === 'function' ? getBasePath() : './') + 'index.html';
  Promise.resolve(logoutPromise).catch(function () {}).finally(function () {
    if (isInsideIframe) {
      try {
        window.top.location.replace(new URL(targetUrl, window.location.href).href);
        return;
      } catch (e) {}
    }
    window.location.replace(targetUrl);
  });
}
