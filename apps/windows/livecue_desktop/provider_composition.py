"""One explicit provider choice; no fallback and no construction-time IO."""
def compose(provider='groq',**kwargs):
    if provider!='groq':raise ValueError('provider_not_implemented')
    from backend.livecue.application.groq_session import GroqSession
    from backend.livecue.application.material_presentation import MaterialPresentation
    from backend.livecue.application.experience_interview import ExperienceInterview
    from backend.livecue.application.presentation_contract import encode as pe,validate as pv
    from backend.livecue.application.interview_contract import encode as ie,validate as iv
    from backend.livecue.application.material_editor import MaterialEditor
    from backend.livecue.application.experience_editor import ExperienceEditor
    from backend.livecue.application.manual_input_editor import ManualInputEditor
    from backend.livecue.application.groq_generation import GroqGeneration
    from backend.livecue.application.desktop_controller import DesktopController
    from backend.livecue.application.presentation_cards import PresentationCardProjector
    from backend.livecue.application.interview_cards import InterviewCardProjector
    access=GroqSession(**kwargs);session=access.session
    materials=MaterialPresentation(session,encoder=pe,validator=pv)
    experiences=ExperienceInterview(session,encoder=ie,validator=iv)
    generation=GroqGeneration(access,materials,experiences)
    controller=DesktopController(session,material_editor=MaterialEditor(materials),experience_editor=ExperienceEditor(experiences),
        manual_input_editor=ManualInputEditor(materials,experiences),generation=generation,
        review_projectors=(PresentationCardProjector(materials),InterviewCardProjector(experiences)))
    access._cleanup.append(controller._generation.cancel)
    return controller,access
