"""Evidence-based fit checks for application preparation."""

from dataclasses import dataclass
import re

from startup_agent.matching.classifier import JobClassifier, JobCategory, OpportunityType
from startup_agent.matching.scorer import SKILL_TAXONOMY


REQUIREMENTS = re.compile(
    r"^(?:minimum|required|basic|essential)\s+(?:qualifications|requirements|skills)"
    r"|^(?:requirements|qualifications|must.haves|what you(?:'ll| will) need|what we(?:'re| are) looking for|who you are)\b", re.I,
)
NEXT_SECTION = re.compile(
    r"^(?:preferred|bonus|nice to have|desirable|responsibilities|what you(?:'ll| will) do|"
    r"about (?:us|the role)|benefits|compensation|why join|how to apply|equal opportunity)\b", re.I,
)
EXPERIENCE = re.compile(r"\b(\d+)(?:\s*(?:[–—-]|to)\s*\d+)?\s*\+?\s*(?:years?|yrs?)\b", re.I)
LOCATION = re.compile(
    r"\b(?:India|Bengaluru|Bangalore|Gurugram|Gurgaon|Delhi|Mumbai|Pune|Hyderabad|Chennai|Noida|"
    r"Anywhere in the World|Worldwide|Global Remote)\b", re.I,
)
RESTRICTIONS = re.compile(
    r"\b(?:security clearance|citizenship required|must be (?:a citizen|authorized to work)|"
    r"no (?:visa )?sponsorship|(?:US|UK|EU|Canada|United States|Europe) only|"
    r"(?:except|excluding|outside) India)\b", re.I,
)


@dataclass(frozen=True)
class Requirement:
    text: str
    status: str
    evidence: str = ""
    experience_gap: bool = False


@dataclass(frozen=True)
class Fit:
    verdict: str
    reason: str
    requirements: tuple[Requirement, ...] = ()
    flags: tuple[str, ...] = ()

    @property
    def evidence(self):
        return tuple(dict.fromkeys(item.evidence for item in self.requirements if item.evidence))


def literal_in(term, text):
    return bool(re.search(r"(?<![\w+])" + re.escape(term) + r"(?![\w+])", text, re.I))


def requirement_lines(description):
    active = False
    for line in description.splitlines():
        line = line.strip(" \t•*-")
        if REQUIREMENTS.search(line):
            active = True
            if ":" in line and line.partition(":")[2].strip():
                yield line.partition(":")[2].strip()
            continue
        if NEXT_SECTION.search(line):
            active = False
            continue
        if (active and line) or re.search(r"\b(?:must have|must be|required to|minimum of)\b", line, re.I):
            yield line


def evaluate_fit(posting, profile, evidence, controls):
    classifier = JobClassifier()
    title, description = posting.title, posting.description
    category = classifier.classify_category(title, description)
    opportunity = classifier.determine_opportunity_type(title, description=description)
    if classifier.is_unrelated(title) or opportunity == OpportunityType.SENIOR_STAFF:
        return Fit("Skip", "The role falls outside the configured early-career technical scope.")
    early = re.search(r"\b(?:intern(?:ship)?|apprentice|co-op|new grad|junior|fresher|entry.level|undergraduate)\b",
                      f"{title}\n{description}", re.I)
    if not early or (category == JobCategory.UNRELATED and not classifier.has_software_engineering_responsibilities(description)):
        return Fit("Skip", "The employer description does not establish an early-career software role.")
    target_titles = controls.get("target_titles") or []
    if target_titles and not any(literal_in(term, title) for term in target_titles):
        return Fit("Skip", "The title is outside the configured targets.")
    allowed_locations = controls.get("locations") or []
    location_ok = any(literal_in(item, posting.location) for item in allowed_locations) if allowed_locations else LOCATION.search(posting.location)
    flags = []
    restriction = RESTRICTIONS.search(posting.location + "\n" + description)
    if restriction:
        flags.append(f"Review stated eligibility restriction: {restriction[0]}.")
    if not location_ok:
        flags.append("The employer's listing does not establish eligibility for the configured locations.")
    if re.search(r"\b(?:unpaid|commission.only|training fee|application fee)\b", description, re.I):
        flags.append("The posting mentions unpaid work or a fee.")
    floor = controls.get("salary_floor")
    if floor:
        # Floors and listed compensation can use different currencies or periods.
        # Require a user-reviewed exact listing phrase rather than guessing units.
        approved = controls.get("approved_compensation_phrases") or []
        if not any(literal_in(value, description) for value in approved):
            flags.append(f"Compensation could not be verified against the configured floor ({floor}).")

    configured_terms = {skill.casefold() for skill in profile.all_skills}
    for project in profile.projects:
        configured_terms.update(skill.casefold() for skill in project.technologies)
    taxonomy = {name: tuple(alias for alias in aliases if len(alias) >= 3)
                for name, aliases in SKILL_TAXONOMY.items()}
    taxonomy.update({term: (term,) for term in (
        "terraform", "next.js", "angular", "vue", "swift", "kotlin", "scala", "ruby",
        "spark", "linux", "cicd", "ci/cd", "jenkins", "azure", "pytorch", "tensorflow",
    )})
    known_aliases = {alias for aliases in taxonomy.values() for alias in aliases}
    taxonomy.update({term: (term,) for term in configured_terms - known_aliases if len(term) >= 3})
    requirements = []
    for line in dict.fromkeys(requirement_lines(description)):
        duration = EXPERIENCE.search(line)
        if duration and re.search(r"\b(?:experience|commercial|professional|working)\b", line, re.I):
            required = int(duration[1]) * 12
            months = int(controls.get("verified_experience_months", 0))
            if required:
                verified_line = controls.get("experience_evidence")
                related = str(verified_line) if verified_line in evidence else ""
                if required <= months and related:
                    requirements.append(Requirement(line, "Meets", related))
                else:
                    flexible = bool(re.search(r"\b(?:preferred|ideally|flexible|equivalent)\b", line, re.I))
                    stretch = flexible and 0 < required - months <= int(controls.get("stretch_months", 6))
                    requirements.append(Requirement(line, "Partly" if stretch else "Missing", related, stretch))
                continue
        degree = re.search(r"\b(?:bachelor'?s|b\.?tech|undergrad(?:uate)?|master'?s|ph\.?d|degree)\b", line, re.I)
        if degree:
            education = next((item for item in evidence if re.search(r"\b(?:b\.?tech|bachelor|undergrad)\b", item, re.I)), "")
            advanced = re.search(r"\b(?:master'?s|ph\.?d|doctorate)\b", line, re.I)
            completed = re.search(r"\b(?:completed|graduated|hold|earned)\b", line, re.I)
            current_student_allowed = re.search(r"\b(?:pursuing|enrolled|students?|undergrad(?:uate)?s?)\b", line, re.I)
            grad_year = re.search(r"\b(?:graduat\w*|class of)\b.{0,28}\b(20\d{2})\b", line, re.I)
            year_ok = not grad_year or grad_year[1] in profile.current_education.expected_graduation
            meets = education and not advanced and not completed and year_ok and (
                current_student_allowed or not profile.current_education.expected_graduation
            )
            requirements.append(Requirement(line, "Meets" if meets else "Missing", education))
            if not meets:
                continue
        terms = [aliases for aliases in taxonomy.values() if any(literal_in(term, line) for term in aliases)]
        if degree and not terms:
            continue
        proofs = [next((item for item in evidence if any(literal_in(term, item) for term in aliases)), "") for aliases in terms]
        if not terms:
            proof = next((item for item in evidence if literal_in(line, item)), "")
            requirements.append(Requirement(line, "Meets" if proof else "Missing", proof))
        else:
            matched = [item for item in dict.fromkeys(proofs) if item]
            if re.search(r"\b(?:one of|either|or)\b", line, re.I) and not re.search(r"\band\b", line, re.I):
                status = "Meets" if matched else "Missing"
            else:
                status = "Meets" if all(proofs) else "Partly" if matched else "Missing"
            requirements.append(Requirement(line, status, " / ".join(matched)))

    must = tuple(requirements)
    if flags or not must or any(item.status != "Meets" and not item.experience_gap for item in must):
        reason = flags[0] if flags else "The job has a requirement without confirmed evidence." if must else "The employer description has no identifiable must-haves."
        return Fit("Skip", reason, must, tuple(flags))
    gaps = [item for item in must if item.experience_gap]
    if len(gaps) == 1 and any(item.status == "Meets" for item in must):
        return Fit("Stretch", "The other checked requirements have evidence. The stated experience preference is a stretch.", must)
    if gaps:
        return Fit("Skip", "Multiple experience requirements are unverified.", must)
    return Fit("Apply", "The checked must-haves have evidence and the employer lists a compatible location.", must)
