(async () => {
    const panel = document.querySelector('[data-portfolio-summary]');
    if (!panel) return;
    const money = new Intl.NumberFormat('en-US', {style: 'currency', currency: 'USD'});
    try {
        const response = await fetch(panel.dataset.portfolioSummary, {
            headers: {Accept: 'application/json'}, credentials: 'same-origin', cache: 'no-store',
        });
        if (!response.ok || response.redirected) return;
        const {summary} = await response.json();
        if (summary.market_value === null) return;
        const label = summary.stale ? 'Last known USD value' : 'USD portfolio value';
        panel.querySelector('[data-portfolio-value]').textContent = `${money.format(Number(summary.market_value))} · ${label}`;
        if (summary.day_change !== null) {
            const amount = Number(summary.day_change);
            const movement = panel.querySelector('[data-portfolio-movement]');
            movement.textContent = `${amount > 0 ? '+' : ''}${money.format(amount)} on the day`;
            movement.classList.toggle('market-positive', amount > 0);
            movement.classList.toggle('market-negative', amount < 0);
            movement.hidden = false;
        }
    } catch (_) {
        // The portfolio link and saved position count are still available.
    }
})();
