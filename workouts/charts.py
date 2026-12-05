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
    import matplotlib.dates as dates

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
    background, muted, bright = '#101923', '#afbfcc', '#4de0d1'
    with _lock:
        figure = Figure(figsize=(6.8, 4.7 * len(metrics)), dpi=160, layout='constrained', facecolor=background)
        FigureCanvasAgg(figure)
        figure.suptitle(fill(title, 38), fontsize=21, color='#eef5fa', weight='medium')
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
                xs, ys = [p[0] for p in points], [p[1] for p in points]
                ax.plot(xs, ys, color=bright, linewidth=2.3,
                        marker='o' if len(points) <= 40 else None, markersize=4)
                selected = next((i for i, p in enumerate(points) if p[2] == selected_id), len(points)-1)
                ax.scatter([xs[selected]], [ys[selected]], s=45, color=bright, zorder=4)
                value_label = format_axis_number(ys[selected])
                ax.annotate(value_label, (xs[selected], ys[selected]), xytext=(0,13), textcoords='offset points',
                            ha='right' if selected == len(points)-1 else 'center', color='#eef5fa', fontsize=17, weight='medium',
                            bbox=dict(facecolor=background, edgecolor='none', pad=.25))
                # Приближаем шкалу, но оставляем числовые подписи реального объёма.
                padding = max((max(ys)-min(ys))*.25, max(ys)*.05, 1)
                ax.set_ylim(max(0,min(ys)-padding), max(ys)+padding*1.5)
                margin = max((xs[-1] - xs[0]) * .05, timedelta(hours=2))
                ax.set_xlim(xs[0] - margin, xs[-1] + margin)
                zone = xs[0].tzinfo
                many_years = xs[0].year != xs[-1].year
                same_day = xs[0].date() == xs[-1].date() or (
                    len(points) <= 10 and len({x.date() for x in xs}) < len(xs))
                def date_label(value, position=None, zone=zone, many_years=many_years, same_day=same_day):
                    day = dates.num2date(value, tz=zone)
                    label = f'{day.day} {months[day.month-1]}'
                    if many_years:
                        label += f'\n{day.year}'
                    elif same_day:
                        label += day.strftime('\n%H:%M')
                    return label
                if len(points) <= 10:
                    ax.set_xticks(sorted({dates.date2num(x) for x in xs}))
                else:
                    ax.xaxis.set_major_locator(dates.AutoDateLocator(tz=zone, minticks=3, maxticks=4))
                ax.xaxis.set_major_formatter(FuncFormatter(date_label))
                if not many_years:
                    ax.set_xlabel(str(xs[0].year), color=muted, fontsize=16, loc='right')
            else:
                ax.text(.5,.5,'Нет подходящих числовых данных',transform=ax.transAxes,ha='center',color=muted)
            ax.set_title(label + ' · ' + unit, fontsize=17, color=muted, loc='left', pad=22)
            ax.yaxis.set_major_locator(MaxNLocator(nbins=3))
            ax.yaxis.set_major_formatter(FuncFormatter(format_axis_number))
            ax.tick_params(axis='both', colors=muted, length=0, pad=12, labelsize=17)
            for spine in ax.spines.values():
                spine.set_visible(False)
            ax.grid(False)
        # Проверяем реальные размеры надписей. Убираем только подписи, не точки.
        figure.canvas.draw()
        renderer = figure.canvas.get_renderer()
        for ax in figure.axes:
            labels = ax.get_xticklabels()
            ticks = ax.get_xticks()
            if len(labels) < 2:
                continue
            labels[0].set_ha('left')
            labels[-1].set_ha('right')
            kept = [0]
            for i in range(1, len(labels)-1):
                if labels[kept[-1]].get_window_extent(renderer).x1 + 18 < labels[i].get_window_extent(renderer).x0:
                    kept.append(i)
            while kept and labels[kept[-1]].get_window_extent(renderer).x1 + 18 >= labels[-1].get_window_extent(renderer).x0:
                kept.pop()
            kept.append(len(labels)-1)
            ax.set_xticks([ticks[i] for i in kept])
            ax.get_xticklabels()[0].set_ha('left')
            ax.get_xticklabels()[-1].set_ha('right')
        output = BytesIO()
        figure.savefig(output,format='png',facecolor=background)
        figure.clear()
        return output.getvalue()
