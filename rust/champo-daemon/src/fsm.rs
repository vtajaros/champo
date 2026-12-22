use champo_proto::{AssistantState, ChampoError};

/// Authoritative validated finite state machine matching `backend/src/champo/core/fsm.py`.
#[derive(Debug, Clone)]
pub struct AssistantFsm {
    state: AssistantState,
}

impl Default for AssistantFsm {
    fn default() -> Self {
        Self::new(AssistantState::Idle)
    }
}

impl AssistantFsm {
    pub fn new(initial: AssistantState) -> Self {
        Self { state: initial }
    }

    pub fn state(&self) -> AssistantState {
        self.state
    }

    pub fn can_transition(&self, to: AssistantState) -> bool {
        if to == self.state {
            return true;
        }
        allowed_transition(self.state, to)
    }

    /// Transition to `to`. Returns `Ok(Some(prev))` if state changed, `Ok(None)` if no-op,
    /// or `Err(ChampoError::InvalidRequest)` if the transition edge is disallowed.
    pub fn transition(&mut self, to: AssistantState) -> Result<Option<AssistantState>, ChampoError> {
        let prev = self.state;
        if to == prev {
            return Ok(None);
        }
        if !allowed_transition(prev, to) {
            return Err(ChampoError::invalid_request(format!(
                "Invalid state transition: {} -> {}",
                prev.as_wire(),
                to.as_wire()
            )));
        }
        self.state = to;
        Ok(Some(prev))
    }
}

fn allowed_transition(from: AssistantState, to: AssistantState) -> bool {
    use AssistantState::*;
    matches!(
        (from, to),
        (Idle, Processing | Listening | Error)
            | (Listening, Processing | Idle | Error)
            | (Processing, Executing | Speaking | Idle | Error)
            | (Executing, Processing | Idle | Error)
            | (Speaking, Idle | Listening | Error)
            | (Error, Idle)
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn enforces_valid_and_invalid_edges() {
        let mut fsm = AssistantFsm::default();
        assert_eq!(fsm.transition(AssistantState::Idle).unwrap(), None);
        assert_eq!(
            fsm.transition(AssistantState::Processing).unwrap(),
            Some(AssistantState::Idle)
        );
        assert_eq!(
            fsm.transition(AssistantState::Speaking).unwrap(),
            Some(AssistantState::Processing)
        );
        // Barge-in SPEAKING -> LISTENING is pre-allowed.
        assert_eq!(
            fsm.transition(AssistantState::Listening).unwrap(),
            Some(AssistantState::Speaking)
        );
        // LISTENING -> SPEAKING is invalid.
        assert!(fsm.transition(AssistantState::Speaking).is_err());
    }
}
