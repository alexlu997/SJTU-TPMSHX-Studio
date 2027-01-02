"""Audit continuous studies before selection. Official adjoint roles need a separate selector."""

from dataclasses import dataclass
from pathlib import Path

from tm1.file_io.text_file import read_json


@dataclass(frozen=True)
class ContinuousSelection:
    frozen: dict | None
    history: tuple[dict, ...]
    front: tuple[int, ...]

    def select(self, index):
        if type(index) is not int or index not in self.front:
            raise ValueError('所选连续场不属于已完成的 Pareto 方案')
        return self.history[index]


def check_front_indices(report, expected):
    indices = report.get('pareto_indices')
    if not isinstance(indices, list) or any(type(i) is not int for i in indices) or indices != expected:
        raise ValueError('归档 Pareto 索引与可行方案的目标观测不一致')


def audited_continuous_data(report, study_dir=None, *, original=None, read_input=read_json):
    """Derive the front from observations. Check all batches for a directory export or selection."""
    from .multi_condition_optimizer import (
        _check_saved_batches, _checked_front, validate_continuous_search,
    )

    if report.get('format', 'optimization_v1') != 'optimization_v1':
        raise ValueError('select a continuous optimization report')
    frozen = None
    if study_dir is None:
        front = _checked_front(report, report.get('mass_requirements'))
    else:
        root = Path(study_dir).resolve()
        frozen = read_input(root / 'optimization-input.json')
        if frozen.get('format') != 'optimization_v1':
            raise ValueError('saved search does not have a supported fixed input')
        front = validate_continuous_search(frozen, report, original)
    check_front_indices(report, front)
    if study_dir is not None:
        _check_saved_batches(root, frozen, report)
        current = read_json(root / 'optimization.json')
        check_front_indices(current, front)
        if current != report:
            raise ValueError('caller optimization report differs from the current optimization.json')
    return ContinuousSelection(frozen, tuple(report['history']), tuple(front))


def select_continuous_field(report, index, *, study_dir=None):
    """Select a study row or the only field in a standalone geometry record."""
    if study_dir is None and 'design_budget' not in report and len(report['history']) == 1:
        row = report['history'][0]
        if 'objectives' not in row:
            check_front_indices(report, [0])
            if (report.get('format') != 'optimization_v1' or type(row['index']) is not int
                    or row['index'] != 0 or row['status'] != 'completed'):
                raise ValueError('select a completed continuous field')
            return ContinuousSelection(None, (row,), (0,)).select(index)
    return audited_continuous_data(report, study_dir).select(index)


def validate_continuous_selection(study_dir, record, design_index):
    """Check the row that load_design reads from this report."""
    selection = audited_continuous_data(record, study_dir)
    selection.select(design_index)
    return selection.frozen
