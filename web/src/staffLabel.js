// The staff selectors tell a stand from a chair: «<Имя> — администратор». The label is only
// display text — whatever needs the bare name (a section title) reads `option.dataset.name`.
const ROLE_KEYS = {
  administrator: 'dash.staffRoleAdministrator',
  barber: 'dash.staffRoleBarber',
  mixed: 'dash.staffRoleMixed',
};

// A row of the dashboard API names its branch by `company_title`; a branch without one is shown by its id.
export function branchRowTitle(row, translate) {
  return row.company_title || translate('dash.branchFallbackWithId', { id: row.company_id });
}

export function staffRoleLabel(category, translate) {
  const key = ROLE_KEYS[category];
  return key ? translate(key) : '';
}

// A dismissed person stays listed for the months they worked in, and YClients makes a new card when someone is
// rehired: only the mark tells «Виктория» of October from «Виктория» of today. `is_active` is the staff list's flag.
export function staffFiredMark(staff, translate) {
  return staff.is_active === false ? translate('dash.staffFired') : '';
}

// `name` is what titles show (with the branch when the list spans several); `text` is the option text.
// A barber's level («ПРЕМИУМ-барбер») says more than the generic role word, so it takes its place;
// a mixed person keeps the administrator part next to it: «ПРЕМИУМ-барбер / администратор». The administrator
// position is not a level: it reads as the role word, in the page's language.
// A dismissed person is marked in `text` only: the bare `name` still reads as the person in a section title.
export function staffOption(staff, { branchTitle = '', translate }) {
  const base = String(staff.name ?? '');
  const name = branchTitle ? `${base} · ${branchTitle}` : base;
  const level = staff.level?.kind === 'administrator' ? '' : staff.level?.title;
  const role = level
    ? (staff.category === 'mixed' ? `${level} / ${staffRoleLabel('administrator', translate)}` : level)
    : staffRoleLabel(staff.category, translate);
  const text = role ? `${base} — ${role}${branchTitle ? ` · ${branchTitle}` : ''}` : name;
  const fired = staffFiredMark(staff, translate);
  return { name, text: fired ? `${text} · ${fired}` : text };
}

// Options of a staff selector: the branch is named in the label unless exactly one is chosen (the list then spans
// several). Shared by the dashboard and the report viewer, which draw the options their own way.
export function staffFilterOptions(staffItems, { singleBranch, translate }) {
  return (staffItems || []).map((staff) => ({
    value: staff.id,
    ...staffOption(staff, { branchTitle: singleBranch ? '' : branchRowTitle(staff, translate), translate }),
  }));
}

// The hand-entry editors are for administrators only: a person who is a barber all period has no row there.
export function administratorsOnly(staffItems) {
  return (staffItems || []).filter((staff) => staff.category === 'administrator' || staff.category === 'mixed');
}
