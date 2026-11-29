# Построение PNG в памяти, без запросов в Telegram и SQLite.
# Рендер вызывается в отдельном потоке; lock защищает matplotlib.
"""Standalone PNG charts in memory; no GUI, database writes or network."""
from io import BytesIO
from datetime import timedelta
from math import isfinite
from textwrap import fill
from threading import Lock

_lock = Lock()  # matplotlib is not thread safe; rendering runs off the event loop.


def format_axis_number(value, position=None):
    text = f'{value:,.2f}'.rstrip('0').rstrip('.')
    return text.replace(',', ' ').replace('.', ',')


def render_chart(records, title, *, exercise_label=None, selected_id=None, metric=None):
    from matplotlib.figure import Figure
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.ticker import MaxNLocator, FuncFormatter
    from math import ceil

    rows = sorted((r for r in records if r['date'] is not None),
                  key=lambda r: (r['date'].timestamp(), r['id']))
    if not rows:
        return None
    weighted = metric != 'reps' and any(float(r['metrics'].get('volume', 0)) > 0 for r in rows)
    field, label, unit = ('volume', 'Рабочий объём', 'кг·повт.') if weighted else ('reps', 'Рабочие повторения', 'повт.')
    metrics = [(field, label, unit)]
    if exercise_label and any(float(r['metrics'].get('maximum') or 0) > 0 for r in rows):
        metrics.insert(0, ('maximum', exercise_label, 'кг'))
    months = ['янв','фев','мар','апр','май','июн','июл','авг','сен','окт','ноя','дек']
    background, muted, bright = '#10151f', '#9aaac0', '#36e7df'
    with _lock:
        figure = Figure(figsize=(8, 4.1 * len(metrics)), dpi=130, layout='constrained', facecolor=background)
        FigureCanvasAgg(figure)
        figure.suptitle(fill(title, 55), fontsize=15, color='#f0f5ff', weight='bold')
        for index, (field, label, unit) in enumerate(metrics, 1):
            ax = figure.add_subplot(len(metrics), 1, index, facecolor=background)
            points = []
            for record in rows:
                try:
                    value = float(record['metrics'][field])
                except (ValueError, TypeError, OverflowError):
                    continue
                if isfinite(value):
                    points.append((record['date'], value, record['id']))
            if points:
                xs, ys = list(range(len(points))), [p[1] for p in points]
                for width, alpha in [(10,.035),(6,.06)]:
                    ax.plot(xs, ys, color=bright, linewidth=width, alpha=alpha)
                ax.plot(xs, ys, color=bright, linewidth=2.3,
                        marker='o' if len(points) <= 40 else None, markersize=4)
                selected = next((i for i, p in enumerate(points) if p[2] == selected_id), len(points)-1)
                ax.scatter([selected], [ys[selected]], s=45, color='#f0fffe', edgecolor=bright, zorder=4)
                value_label = format_axis_number(ys[selected])
                ax.annotate(value_label, (selected, ys[selected]), xytext=(0,13), textcoords='offset points',
                            ha='right' if selected == len(points)-1 else 'center', color='#f0f5ff', fontsize=11, weight='bold')
                # Приближаем шкалу, но оставляем числовые подписи реального объёма.
                padding = max((max(ys)-min(ys))*.25, max(ys)*.05, 1)
                ax.set_ylim(max(0,min(ys)-padding), max(ys)+padding*1.5)
                ax.set_xlim(-.4, max(.4,len(points)-.6))
                step = max(1, ceil(len(points)/10))
                ticks = list(range(0,len(points),step))
                if ticks[-1] != len(points)-1:
                    if len(ticks)>1 and len(points)-1-ticks[-1] < step/2:
                        ticks.pop()
                    ticks.append(len(points)-1)
                ax.set_xticks(ticks, [f'{points[i][0].day}\n{months[points[i][0].month-1]}' for i in ticks])
            else:
                ax.text(.5,.5,'Нет подходящих числовых данных',transform=ax.transAxes,ha='center',color=muted)
            ax.set_title(label, fontsize=11, color=muted, loc='left', pad=17)
            ax.set_ylabel(unit, color=muted, fontsize=9)
            ax.yaxis.set_major_locator(MaxNLocator(nbins=3))
            ax.yaxis.set_major_formatter(FuncFormatter(format_axis_number))
            ax.tick_params(axis='both', colors=muted, length=0, pad=9, labelsize=9)
            for spine in ax.spines.values():
                spine.set_visible(False)
            ax.grid(False)
        output = BytesIO()
        figure.savefig(output,format='png',facecolor=background)
        figure.clear()
        return output.getvalue()
