/* Renders the customer's order payment page.

   Kept in its own file rather than inline because this page runs under the
   strict content security policy (script-src 'self'), which blocks inline
   script. Every value is written with textContent, never innerHTML: the
   product name comes from a merchant's own catalog, but it still reaches this
   page over the network and is not trusted markup. */
(function () {
  const params = new URLSearchParams(window.location.search);
  const orderId = (params.get('order') || '').trim();
  const tenantId = (params.get('tenant') || '').trim();

  const heading = document.getElementById('pay-heading');
  const summary = document.getElementById('pay-summary');
  const button = document.getElementById('pay-button');
  const note = document.getElementById('pay-note');
  const noteOrder = document.getElementById('pay-note-order');

  function fail(message) {
    heading.textContent = 'We could not load this order';
    summary.textContent = message;
  }

  function money(amount, currency) {
    try {
      return new Intl.NumberFormat('en-IN', {
        style: 'currency', currency: currency || 'INR', maximumFractionDigits: 2,
      }).format(amount);
    } catch (error) {
      return `${currency || 'INR'} ${amount}`;
    }
  }

  if (!orderId) {
    fail('This link is missing its order reference. Please reopen the link from your chat.');
    return;
  }

  const headers = tenantId ? { 'X-Tenant-ID': tenantId } : {};

  fetch(`/orders/${encodeURIComponent(orderId)}/pay-summary`, { headers })
    .then((response) => {
      if (response.status === 404) throw new Error('That order reference was not found. Please check the link in your chat.');
      if (response.status === 429) throw new Error('Too many attempts just now. Please wait a moment and reload.');
      if (!response.ok) throw new Error('Something went wrong loading your order. Please reload in a moment.');
      return response.json();
    })
    .then((order) => {
      if (order.status === 'paid' || order.status === 'shipment_created') {
        heading.textContent = 'This order is already paid';
        summary.textContent = `${order.quantity} x ${order.product_name} — nothing further is needed.`;
        return;
      }
      if (!order.payment_page_url) {
        heading.textContent = 'Payment is not set up yet';
        summary.textContent = 'Our team will contact you with payment details shortly.';
        return;
      }

      heading.textContent = `Pay ${money(order.total, order.currency)}`;
      summary.textContent = `${order.quantity} x ${order.product_name} · Order ${order.order_id}`;

      // href is assigned from the merchant's own stored setting, never from the
      // query string, so this page cannot be turned into an open redirect.
      button.href = order.payment_page_url;
      button.hidden = false;
      noteOrder.textContent = order.order_id;
      note.hidden = false;
    })
    .catch((error) => fail(error.message));
})();
