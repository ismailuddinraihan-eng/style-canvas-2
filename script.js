document.addEventListener('DOMContentLoaded', () => {
    const page = document.body.dataset.page;           // 'login' | 'store' | 'cart'
    const uid = document.body.dataset.uid || 'guest';
    const MAX_QTY = 10;

    // ------------------------------------------------------------ helpers
    const esc = (s) => String(s).replace(/[&<>"']/g, (c) =>
        ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    const money = (n) => `৳${Number(n).toLocaleString('en-US')}`;

    async function api(url, method = 'GET', body) {
        const opts = { method, credentials: 'same-origin', headers: {} };
        if (body !== undefined) {
            opts.headers['Content-Type'] = 'application/json';
            opts.body = JSON.stringify(body);
        }
        const res = await fetch(url, opts);
        let data = {};
        try { data = await res.json(); } catch (_) { /* non-JSON response */ }
        if (res.status === 401 && page === 'admin') {
            window.location.href = '/admin/login';
        } else if (res.status === 401 && page !== 'login' && page !== 'admin-login' && url !== '/api/logout') {
            window.location.href = '/';
        }
        return { ok: res.ok, data };
    }

    // Cart persists in localStorage, per user: { "<productId>": qty }
    const CART_KEY = `sc_cart_${uid}`;
    const Cart = {
        read() {
            try {
                const raw = JSON.parse(localStorage.getItem(CART_KEY) || '{}');
                const out = {};
                Object.keys(raw).forEach((id) => {
                    const q = parseInt(raw[id], 10);
                    if (q > 0) out[id] = Math.min(q, MAX_QTY);
                });
                return out;
            } catch (_) { return {}; }
        },
        write(cart) {
            try { localStorage.setItem(CART_KEY, JSON.stringify(cart)); } catch (_) { /* storage blocked */ }
            updateBadge();
        },
        count() { return Object.values(this.read()).reduce((a, b) => a + b, 0); },
        add(id) {
            const c = this.read();
            c[id] = Math.min((c[id] || 0) + 1, MAX_QTY);
            this.write(c);
        },
        set(id, qty) {
            const c = this.read();
            if (qty <= 0) delete c[id]; else c[id] = Math.min(qty, MAX_QTY);
            this.write(c);
        },
        clear() { this.write({}); },
        items() { return Object.entries(this.read()).map(([id, qty]) => ({ id: Number(id), qty })); }
    };

    const cartCountElem = document.getElementById('cartCount');
    function updateBadge() { if (cartCountElem) cartCountElem.innerText = Cart.count(); }
    updateBadge();

    // Toast notification
    const toast = document.createElement('div');
    toast.className = 'cart-notification';
    document.body.appendChild(toast);
    let toastTimer;
    function showToast(message) {
        toast.innerText = message;
        toast.classList.add('show');
        clearTimeout(toastTimer);
        toastTimer = setTimeout(() => toast.classList.remove('show'), 2000);
    }

    // Logout (store + cart pages)
    const logoutBtn = document.getElementById('logoutBtn');
    if (logoutBtn) {
        logoutBtn.addEventListener('click', async () => {
            await api('/api/logout', 'POST', {});
            window.location.href = '/';
        });
    }

    // Shared: scroll-to-top, FAQ, newsletter
    const scrollTopBtn = document.getElementById('scrollTopBtn');
    if (scrollTopBtn) {
        scrollTopBtn.addEventListener('click', () => window.scrollTo({ top: 0, behavior: 'smooth' }));
    }

    const faqQuestions = document.querySelectorAll('.faq-question');
    faqQuestions.forEach((question) => {
        question.addEventListener('click', () => {
            const faqItem = question.parentElement;
            faqItem.classList.toggle('active');
            faqQuestions.forEach((other) => {
                if (other.parentElement !== faqItem) other.parentElement.classList.remove('active');
            });
        });
    });

    const newsletterForm = document.getElementById('newsletterForm');
    if (newsletterForm) {
        newsletterForm.addEventListener('submit', (e) => {
            e.preventDefault();
            newsletterForm.reset();
            showToast('✉️ Thanks for subscribing!');
        });
    }

    // ------------------------------------------------------------ LOGIN / SIGN-UP
    if (page === 'login') {
        const form = document.getElementById('authForm');
        const tabs = document.querySelectorAll('.auth-tab');
        const nameGroup = document.getElementById('nameGroup');
        const nameInput = document.getElementById('authName');
        const idInput = document.getElementById('authIdentifier');
        const pwInput = document.getElementById('authPassword');
        const submitBtn = document.getElementById('authSubmit');
        const msg = document.getElementById('loginMessage');
        let mode = 'login';

        function setMode(next) {
            mode = next;
            tabs.forEach((t) => {
                const on = t.dataset.mode === mode;
                t.classList.toggle('active', on);
                t.setAttribute('aria-selected', on);
            });
            nameGroup.hidden = mode !== 'signup';
            submitBtn.innerText = mode === 'signup' ? 'Create Account' : 'Log In';
            pwInput.autocomplete = mode === 'signup' ? 'new-password' : 'current-password';
            msg.innerText = '';
        }
        tabs.forEach((t) => t.addEventListener('click', () => setMode(t.dataset.mode)));

        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            msg.style.color = '#d32f2f';
            const identifier = idInput.value.trim();
            const password = pwInput.value;
            const name = nameInput.value.trim();

            if (mode === 'signup' && name.length < 2) { msg.innerText = 'Please enter your name.'; return; }
            if (!identifier || !password) { msg.innerText = 'Enter your email or phone number and password.'; return; }

            submitBtn.disabled = true;
            try {
                const payload = mode === 'signup' ? { name, identifier, password } : { identifier, password };
                const { data } = await api(mode === 'signup' ? '/api/signup' : '/api/login', 'POST', payload);
                if (data.status === 'success') {
                    msg.style.color = '#2e7d32';
                    msg.innerText = mode === 'signup'
                        ? 'অ্যাকাউন্ট তৈরি হয়েছে! স্বাগতম 🚀'
                        : 'স্বাগতম! লগইন সফল হয়েছে। 🚀';
                    document.body.classList.add('page-leaving');
                    setTimeout(() => { window.location.href = '/store'; }, 550);
                } else {
                    msg.innerText = data.message || 'Something went wrong. Please try again.';
                    submitBtn.disabled = false;
                }
            } catch (err) {
                console.error('Error:', err);
                msg.innerText = 'সার্ভারের সাথে সংযোগ স্থাপন করা যায়নি!';
                submitBtn.disabled = false;
            }
        });
    }

    // ------------------------------------------------------------ STORE
    if (page === 'store') {
        // Search: filters the grid live
        const searchBtn = document.getElementById('searchBtn');
        const searchInput = document.getElementById('searchInput');
        const cards = document.querySelectorAll('.product-card');
        const noResults = document.getElementById('noResults');

        function runSearch() {
            const q = searchInput.value.trim().toLowerCase();
            let shown = 0;
            cards.forEach((card) => {
                const match = !q || card.dataset.name.includes(q);
                card.hidden = !match;
                if (match) shown++;
            });
            noResults.hidden = shown !== 0;
            if (q) document.getElementById('products').scrollIntoView({ behavior: 'smooth' });
        }
        if (searchBtn && searchInput) {
            searchBtn.addEventListener('click', runSearch);
            searchInput.addEventListener('keydown', (e) => { if (e.key === 'Enter') runSearch(); });
            searchInput.addEventListener('input', () => { if (!searchInput.value) runSearch(); });
        }

        // Add to Cart
        document.querySelectorAll('.add-to-cart-btn').forEach((button) => {
            button.addEventListener('click', (e) => {
                const btn = e.currentTarget;
                const id = btn.getAttribute('data-id');
                const productName = btn.getAttribute('data-name') || 'Product';
                Cart.add(id);

                btn.innerText = 'Added! ✓';
                btn.style.backgroundColor = '#27ae60';
                setTimeout(() => {
                    btn.innerText = 'Add to Cart';
                    btn.style.backgroundColor = '';
                }, 1500);

                showToast(`🛒 "${productName}" cart-এ যোগ করা হয়েছে!`);
            });
        });
    }

    // ------------------------------------------------------------ CART & PAYMENT
    if (page === 'cart') {
        const FREE_OVER = Number(document.body.dataset.freeOver || 0);
        const emptyCart = document.getElementById('emptyCart');
        const layout = document.getElementById('cartLayout');
        const linesBox = document.getElementById('cartLines');
        const form = document.getElementById('checkoutForm');
        const orderMsg = document.getElementById('orderMessage');
        const placeBtn = document.getElementById('placeOrderBtn');
        const confirmation = document.getElementById('confirmation');
        const payRadios = document.querySelectorAll('input[name="payment"]');
        const payPanels = document.querySelectorAll('.pay-panel');
        const PAY_LABELS = { cod: 'Cash on Delivery', bkash: 'bKash', nagad: 'Nagad', card: 'Card' };
        const $ = (id) => document.getElementById(id);

        async function render() {
            const { data } = await api('/api/cart/validate', 'POST', { items: Cart.items() });
            if (data.status !== 'success') return;

            // Drop anything the server no longer knows about, and sync clamped quantities.
            const synced = {};
            data.lines.forEach((l) => { synced[l.id] = l.qty; });
            Cart.write(synced);

            const hasItems = data.lines.length > 0;
            emptyCart.hidden = hasItems;
            layout.hidden = !hasItems;
            if (!hasItems) return;

            linesBox.innerHTML = data.lines.map((l) => `
                <div class="cart-line" data-id="${l.id}">
                    <div class="cart-line-icon"><i class="fa-solid ${esc(l.icon)}"></i></div>
                    <div class="cart-line-info">
                        <h3>${esc(l.name)}</h3>
                        <span class="cart-line-price">${money(l.price)} each</span>
                    </div>
                    <div class="qty-controls">
                        <button type="button" class="qty-btn" data-action="dec" aria-label="Decrease quantity">−</button>
                        <span class="qty-value" aria-live="polite">${l.qty}</span>
                        <button type="button" class="qty-btn" data-action="inc" aria-label="Increase quantity" ${l.qty >= MAX_QTY ? 'disabled' : ''}>+</button>
                    </div>
                    <div class="cart-line-total">${money(l.line_total)}</div>
                    <button type="button" class="remove-btn" data-action="remove" aria-label="Remove ${esc(l.name)}"><i class="fa-solid fa-trash-can"></i></button>
                </div>`).join('');

            $('sumSubtotal').innerText = money(data.subtotal);
            $('sumDelivery').innerText = data.delivery === 0 ? 'Free' : money(data.delivery);
            $('sumTotal').innerText = money(data.total);
            const missing = FREE_OVER - data.subtotal;
            $('freeHint').innerText = missing > 0 ? `Add ${money(missing)} more for free delivery.` : 'You got free delivery!';
        }

        linesBox.addEventListener('click', (e) => {
            const btn = e.target.closest('[data-action]');
            if (!btn) return;
            const id = btn.closest('.cart-line').dataset.id;
            const current = Cart.read()[id] || 0;
            const action = btn.dataset.action;
            if (action === 'inc') Cart.set(id, current + 1);
            if (action === 'dec') Cart.set(id, current - 1);
            if (action === 'remove') Cart.set(id, 0);
            render();
        });

        // Payment method switching
        function showPanel() {
            const method = document.querySelector('input[name="payment"]:checked').value;
            payPanels.forEach((p) => { p.hidden = p.dataset.panel !== method; });
            document.querySelectorAll('.pay-option').forEach((o) =>
                o.classList.toggle('selected', o.querySelector('input').checked));
            $('sumPayment').innerText = PAY_LABELS[method];
            orderMsg.innerText = '';
        }
        payRadios.forEach((r) => r.addEventListener('change', showPanel));
        showPanel();

        // Light input formatting for card fields
        $('cardNumber').addEventListener('input', (e) => {
            e.target.value = e.target.value.replace(/\D/g, '').slice(0, 19).replace(/(.{4})/g, '$1 ').trim();
        });
        $('cardExpiry').addEventListener('input', (e) => {
            let v = e.target.value.replace(/\D/g, '').slice(0, 4);
            if (v.length > 2) v = `${v.slice(0, 2)}/${v.slice(2)}`;
            e.target.value = v;
        });

        function paymentPayload(method) {
            if (method === 'bkash') return { sender: $('bkashSender').value, trx_id: $('bkashTrx').value };
            if (method === 'nagad') return { sender: $('nagadSender').value, trx_id: $('nagadTrx').value };
            if (method === 'card') return { number: $('cardNumber').value, expiry: $('cardExpiry').value, cvc: $('cardCvc').value };
            return {};
        }

        form.addEventListener('submit', async (e) => {
            e.preventDefault();
            orderMsg.style.color = '#d32f2f';
            const method = document.querySelector('input[name="payment"]:checked').value;
            placeBtn.disabled = true;
            placeBtn.innerText = 'Placing order...';
            try {
                const { data } = await api('/api/orders', 'POST', {
                    items: Cart.items(),
                    name: $('custName').value,
                    phone: $('custPhone').value,
                    address: $('custAddress').value,
                    payment_method: method,
                    payment: paymentPayload(method)
                });
                if (data.status === 'success') {
                    Cart.clear();
                    openReceipt(data.order);
                } else {
                    orderMsg.innerText = data.message || 'Could not place the order.';
                }
            } catch (err) {
                console.error('Error:', err);
                orderMsg.innerText = 'সার্ভারের সাথে সংযোগ স্থাপন করা যায়নি!';
            }
            placeBtn.disabled = false;
            placeBtn.innerText = 'Confirm Order';
        });

        // ---- Order receipt modal
        const receipt = $('receiptModal');
        const PAY_DISPLAY = { COD: 'Cash on Delivery' };

        function openReceipt(o) {
            layout.hidden = true;
            emptyCart.hidden = true;
            $('receiptCode').innerText = o.order_code;
            $('confLines').innerHTML = o.lines.map((l) => `
                <div class="summary-row">
                    <span>${esc(l.name)} × ${l.qty}</span><span>${money(l.line_total)}</span>
                </div>`).join('');
            $('confSubtotal').innerText = money(o.subtotal);
            $('confDelivery').innerText = o.delivery === 0 ? 'Free' : money(o.delivery);
            $('confTotal').innerText = money(o.total);
            const method = PAY_DISPLAY[o.payment.method] || o.payment.method;
            $('confDetails').innerHTML = `
                <dt>Deliver to</dt><dd>${esc(o.customer.name)}, ${esc(o.customer.phone)}<br>${esc(o.customer.address)}</dd>
                <dt>Payment</dt><dd>${esc(method)}${o.payment.transaction_id ? ` · TrxID ${esc(o.payment.transaction_id)}` : ''}<br>${esc(o.payment.note)}</dd>
                <dt>Status</dt><dd>${esc(o.status)}</dd>`;
            receipt.style.display = 'flex';
            document.body.style.overflow = 'hidden';
            $('receiptContinue').focus();
        }

        function closeReceipt() {
            receipt.style.display = 'none';
            document.body.style.overflow = '';
            emptyCart.hidden = false;
        }
        $('closeReceiptBtn').addEventListener('click', closeReceipt);
        receipt.addEventListener('click', (e) => { if (e.target === receipt) closeReceipt(); });
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && receipt.style.display === 'flex') closeReceipt();
        });

        render();
    }

    // ------------------------------------------------------------ ADMIN DASHBOARD
    if (page === 'admin') {
        const STATUSES = JSON.parse(document.body.dataset.statuses || '[]');
        const $ = (id) => document.getElementById(id);
        const ordersBody = $('ordersBody');
        const usersBody = $('usersBody');
        const filterSel = $('statusFilter');
        let orders = [];
        let busy = false;

        const fmtDate = (iso) => {
            const d = new Date(iso);
            return isNaN(d) ? esc(iso || '') : d.toLocaleString('en-GB', {
                day: '2-digit', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit'
            });
        };

        function renderSummary(sum) {
            $('statUsers').innerText = sum.total_users.toLocaleString('en-US');
            $('statOrders').innerText = sum.total_orders.toLocaleString('en-US');
            $('statPending').innerText = sum.pending_orders.toLocaleString('en-US');
            $('statRevenue').innerText = money(sum.total_revenue);
        }

        function renderOrders() {
            const f = filterSel.value;
            const rows = orders.filter((o) => !f || o.status === f);
            $('ordersEmpty').hidden = rows.length !== 0;
            ordersBody.innerHTML = rows.map((o) => {
                const items = o.items.map((i) => `${esc(i.name)} × ${i.qty}`).join('<br>') || '<em>n/a</em>';
                const pay = esc(o.payment_method) + (o.transaction_id ? `<br><small>TrxID: ${esc(o.transaction_id)}</small>` : '');
                const opts = STATUSES.map((st) => `<option value="${st}" ${st === o.status ? 'selected' : ''}>${st}</option>`).join('');
                return `<tr data-id="${o.id}">
                    <td data-label="Order ID"><strong>${esc(o.order_code)}</strong></td>
                    <td data-label="Date / Time">${fmtDate(o.created_at)}</td>
                    <td data-label="Customer">${esc(o.customer_name)}</td>
                    <td data-label="Phone">${esc(o.phone)}</td>
                    <td data-label="Address" class="cell-address">${esc(o.shipping_address)}</td>
                    <td data-label="Items">${items}</td>
                    <td data-label="Total Payable" class="cell-total">${money(o.total_amount)}</td>
                    <td data-label="Payment / TrxID">${pay}</td>
                    <td data-label="Status"><select class="status-select status-${o.status.toLowerCase()}" data-prev="${o.status}" aria-label="Status for ${esc(o.order_code)}">${opts}</select></td>
                </tr>`;
            }).join('');
        }

        function renderUsers(users) {
            $('usersEmpty').hidden = users.length !== 0;
            usersBody.innerHTML = users.map((u) => `<tr>
                <td data-label="User ID">${u.id}</td>
                <td data-label="Name">${esc(u.name)}</td>
                <td data-label="Email / Phone">${esc(u.email_or_phone)}</td>
                <td data-label="Signed Up">${fmtDate(u.created_at)}</td>
            </tr>`).join('');
        }

        function note(id, shown, total, limit) {
            const el = $(id);
            el.hidden = total <= limit;
            el.innerText = `Showing the latest ${shown.toLocaleString('en-US')} of ${total.toLocaleString('en-US')}. Export CSV contains everything.`;
        }

        async function load() {
            if (busy) return;
            busy = true;
            try {
                const { ok, data } = await api('/admin/api/data');
                if (!ok || data.status !== 'success') { showToast(data.message || 'Could not load data.'); return; }
                orders = data.orders;
                renderSummary(data.summary);
                renderOrders();
                renderUsers(data.users);
                note('ordersNote', data.orders.length, data.summary.total_orders, data.limit);
                note('usersNote', data.users.length, data.summary.total_users, data.limit);
                $('updatedAt').innerText = 'Updated ' + new Date().toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
            } catch (err) {
                console.error('Error:', err);
                showToast('Connection problem. Will retry.');
            } finally {
                busy = false;
            }
        }

        // Live status dropdown: saves immediately, reverts on failure.
        ordersBody.addEventListener('change', async (e) => {
            const sel = e.target.closest('.status-select');
            if (!sel) return;
            const id = sel.closest('tr').dataset.id;
            const prev = sel.dataset.prev;
            const next = sel.value;
            sel.disabled = true;
            try {
                const { ok, data } = await api(`/admin/api/orders/${id}/status`, 'POST', { status: next });
                if (ok && data.status === 'success') {
                    sel.dataset.prev = next;
                    sel.className = `status-select status-${next.toLowerCase()}`;
                    const o = orders.find((x) => String(x.id) === String(id));
                    if (o) o.status = next;
                    renderSummary(data.summary);
                    showToast(`✓ ${data.order.order_code} → ${next}`);
                    if (filterSel.value && filterSel.value !== next) renderOrders();
                } else {
                    sel.value = prev;
                    showToast(data.message || 'Could not update status.');
                }
            } catch (err) {
                console.error('Error:', err);
                sel.value = prev;
                showToast('Connection problem. Status not changed.');
            }
            sel.disabled = false;
        });

        filterSel.addEventListener('change', renderOrders);
        $('refreshBtn').addEventListener('click', load);
        load();
        // Pick up new orders automatically, but never while the admin is using a dropdown.
        setInterval(() => {
            const a = document.activeElement;
            if (!document.hidden && !(a && a.tagName === 'SELECT')) load();
        }, 30000);
    }
});
