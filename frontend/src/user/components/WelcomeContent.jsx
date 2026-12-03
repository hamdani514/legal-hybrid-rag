import { useState, useEffect, useMemo, useRef } from 'react';
import { useNavigate, useParams } from 'react-router-dom';
import Sidebar from './Sidebar';
import TopBar from './TopBar';
import ChatInput from './ChatInput';
import useIsMobile from '../hooks/useIsMobile';
import { EMPTY_FILTERS, activeFilterCount } from '../lib/filters';
import EmptyState from './EmptyState';
import ResultsPanel from './ResultsPanel';
import CopyButton from './CopyButton';
import RetrievalLoadingState from './RetrievalLoadingState';
import apiFetch, { clearToken, retryWhileRestarting } from '../../lib/api';
import { validateSessionOrPurge } from '../../lib/sessionManager';
import { toast } from '../../lib/toast';
import { markFresh } from '../../lib/typing';
import { ANSWER_STATUS, answerStatusOf } from '../lib/answerFormat';
import { refreshPlan, setPlanFromServer } from '../lib/plan';
import {
  appendMessages,
  createSession,
  deleteSession,
  fetchSessionsResult,
  loadSession,
  renameSession,
  setPinned,
} from '../lib/chatHistory';
import { chatPath, chatSlug, slugMatches } from '../lib/chatSlug';

// The backend's MAX_QUERY_CHARS; checked here too so a long description gets
// a clear message instead of a validation error.
const MAX_QUERY_CHARS = 4000;

// The most judgments one search shows at first. Further pages of the same
// size come from POST /query/more ("More relevant cases" in ResultsPanel).
const PAGE_SIZE = 10;

/**
 * The server's explanation of an error: a plain-string `detail`, or the
 * `message` of a structured one (the plan guard's daily-limit 403).
 */
const errorDetail = async (res) => {
  try {
    const body = await res.json();
    if (typeof body?.detail === 'string') return body.detail;
    return typeof body?.detail?.message === 'string' ? body.detail.message : '';
  } catch {
    return '';
  }
};

const WelcomeContent = () => {
  const navigate = useNavigate();
  // /chat/<slug> is a saved conversation; /welcome (no slug) is a new query.
  const { slug } = useParams();
  // Read ONCE, not on every render. Re-parsing localStorage each render returns
  // a brand-new object, so any effect depending on it re-runs on every render;
  // an effect that then sets state turns that into an endless request loop.
  // The signed-in user does not change while this screen is mounted (logging
  // out navigates away), so reading it once is also the truthful thing to do.
  const currentUser = useMemo(() => {
    if (!validateSessionOrPurge({ navigate })) {
      return null;
    }
    return JSON.parse(localStorage.getItem('currentUser') || 'null');
  }, [navigate]);

  const [activeTab, setActiveTab] = useState('case');
  const [chatHistory, setChatHistory] = useState([]);
  const [isSearching, setIsSearching] = useState(false);
  // Filters chosen in the query box, for the next search only.
  const [composerFilters, setComposerFilters] = useState(EMPTY_FILTERS);
  // Desktop: a column, open by default. Phone and tablet: a drawer over the page,
  // closed by default, so the conversation gets the whole width.
  const isMobile = useIsMobile();
  const [desktopSidebarOpen, setDesktopSidebarOpen] = useState(true);
  const [mobileSidebarOpen, setMobileSidebarOpen] = useState(false);
  const sidebarOpen = isMobile ? mobileSidebarOpen : desktopSidebarOpen;
  const toggleSidebar = () =>
    isMobile ? setMobileSidebarOpen((v) => !v) : setDesktopSidebarOpen((v) => !v);
  // On a phone, picking something in the drawer closes it.
  const closeDrawer = () => isMobile && setMobileSidebarOpen(false);
  const chatEndRef = useRef(null);

  // ── Saved conversations ─────────────────────────────────────────────────
  // Each exchange is stored server-side under this user, so a refresh, a new
  // device or a later visit still shows what was asked and what came back.
  // The id the token also carries (USr-####). Email is a fallback for older
  // sessions stored before ids were returned, so two users never share a bucket.
  const userId =
    currentUser?.id ||
    currentUser?.user?.id ||
    currentUser?.email ||
    currentUser?.user?.email ||
    '';
  const [sessions, setSessions] = useState([]);
  const [sessionId, setSessionId] = useState('');
  const [historyLoading, setHistoryLoading] = useState(true);
  const [historyFailed, setHistoryFailed] = useState(false);
  // Survives a re-render without re-triggering effects: the conversation the
  // next exchange belongs to, even before React has applied setSessionId.
  const sessionRef = useRef('');
  const searchAbortRef = useRef(null);

  // Authenticate user
  useEffect(() => {
    if (!currentUser) {
      navigate('/login');
    }
  }, [currentUser, navigate]);

  // Scroll to bottom on new message
  useEffect(() => {
    if (chatEndRef.current) {
      chatEndRef.current.scrollIntoView({ behavior: 'smooth' });
    }
  }, [chatHistory, isSearching]);

  // Track active query processing so auto-logout popup never interrupts an ongoing response
  useEffect(() => {
    if (typeof window !== 'undefined') {
      window.__queryProcessing = isSearching;
      window.dispatchEvent(new Event('query-activity-change'));
    }
  }, [isSearching]);

  // Load the saved conversations once, and reopen the one that was last on
  // Signing in always starts on a NEW research query; the saved conversations
  // are one click away in the sidebar rather than reopening by themselves.
  //
  // Depends on `userId` (a string) and nothing else. An object dependency here
  // re-runs on every render, and this effect sets state, which would re-render
  // and run it again without end; a string compares by value, so it does not.
  //
  // Deliberately NOT guarded by a "ran once" ref: under <StrictMode> React
  // mounts, unmounts and remounts in development, so the first run's result is
  // discarded by `live` and such a guard would make the second run skip the
  // fetch entirely - leaving the sidebar empty until something else refreshed
  // it (which is why history only appeared after the first search).
  useEffect(() => {
    if (!userId) return undefined;
    let live = true;
    (async () => {
      const result = await fetchSessionsResult();
      if (!live) return;
      if (result.ok) {
        setSessions(result.sessions);
        setHistoryFailed(false);
      } else {
        setHistoryFailed(true);
      }
      setHistoryLoading(false);
    })();
    return () => {
      live = false;
    };
  }, [userId]);

  // The address decides which conversation is on screen. A click in the
  // history, back and forward, a pasted link and a refresh all arrive here as
  // a change of `slug`, so there is one place that opens a conversation.
  useEffect(() => {
    if (!userId) return;
    if (!slug) {
      // Back on /welcome (New Chat, or the browser's back button).
      if (sessionRef.current) resetConversation();
      return;
    }
    // Already on screen, e.g. the conversation the first question just created.
    if (slugMatches(slug, sessionRef.current)) return;
    // The list is needed to turn the address into a conversation.
    if (historyLoading || historyFailed) return;
    const match = sessions.find((s) => slugMatches(slug, s.session_id));
    if (!match) {
      // Deleted, mistyped, or another user's conversation.
      navigate('/welcome', { replace: true });
      return;
    }
    // Show the current title in the address if the link carried an old one.
    if (slug !== chatSlug(match.session_id, match.title)) {
      navigate(chatPath(match.session_id, match.title), { replace: true });
    }
    openSession(match.session_id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [slug, userId, historyLoading, historyFailed, sessions]);

  const refreshSessions = async () => {
    const result = await fetchSessionsResult();
    if (result.ok) {
      setSessions(result.sessions);
      setHistoryFailed(false);
    }
  };

  /** The conversation to write into, creating one on the first question. */
  const ensureSession = async (firstQuestion) => {
    if (sessionRef.current) return sessionRef.current;
    const created = await createSession(firstQuestion);
    if (created) {
      sessionRef.current = created;
      setSessionId(created);
      // The conversation now exists, so it gets its own address. replace, not
      // push: Back should not return to an empty page for the same chat.
      navigate(chatPath(created, firstQuestion), { replace: true });
    }
    return created;
  };

  /** Store one exchange; never blocks or breaks the answer already on screen. */
  const saveExchange = async (firstQuestion, messages) => {
    const id = await ensureSession(firstQuestion);
    if (!id) return;
    await appendMessages(id, messages);
    refreshSessions();
  };

  /** Load a conversation's messages. Called by the address effect above. */
  const openSession = async (id) => {
    // Claimed before the load, so a list refresh meanwhile does not open it twice.
    sessionRef.current = id;
    setSessionId(id);
    setActiveTab('case');
    const conversation = await loadSession(id);
    if (sessionRef.current !== id) return; // the user moved on while it loaded
    if (!conversation) {
      sessionRef.current = '';
      setSessionId('');
      await refreshSessions();
      navigate('/welcome', { replace: true });
      return;
    }
    setChatHistory(conversation.messages || []);
  };

  /** A click in the history: change the address, and the effect opens it. */
  const goToSession = (id) => {
    const s = sessions.find((x) => x.session_id === id);
    navigate(chatPath(id, s?.title || ''));
  };

  /** Pin a conversation to the top of the sidebar, or unpin it. */
  const pinSession = async (id, pinned) => {
    // Show it immediately, then confirm with the server.
    setSessions((prev) => prev.map((s) => (s.session_id === id ? { ...s, pinned } : s)));
    if (await setPinned(id, pinned)) {
      toast.success(pinned ? 'Conversation pinned.' : 'Conversation unpinned.');
    } else {
      toast.error('The conversation could not be updated. Please try again.');
    }
    await refreshSessions();
  };

  /** Rename a conversation from the sidebar's three-dot menu. */
  const renameSessionTitle = async (id, title) => {
    setSessions((prev) => prev.map((s) => (s.session_id === id ? { ...s, title } : s)));
    // The open conversation's address follows its new name.
    if (sessionRef.current === id) navigate(chatPath(id, title), { replace: true });
    if (await renameSession(id, title)) {
      toast.success('Conversation renamed.');
    } else {
      toast.error('The conversation could not be renamed. Please try again.');
    }
    await refreshSessions();
  };

  const removeSession = async (id) => {
    if (await deleteSession(id)) {
      toast.success('Conversation deleted.');
    } else {
      toast.error('The conversation could not be deleted. Please try again.');
    }
    if (sessionRef.current === id) {
      resetConversation();
      navigate('/welcome', { replace: true });
    }
    await refreshSessions();
  };

  const abortSearch = (reason = 'stop') => {
    if (searchAbortRef.current) {
      searchAbortRef.current.abort(reason);
      searchAbortRef.current = null;
    }
  };

  const handleStopQuery = () => abortSearch('stop');

  useEffect(() => () => abortSearch('reset'), []);

  /** An empty screen for a new query. */
  function resetConversation() {
    abortSearch('reset');
    setChatHistory([]);
    sessionRef.current = '';
    setSessionId('');
    setActiveTab('case');
  }

  if (!currentUser) {
    return null;
  }

  const userEmail = currentUser?.email || currentUser?.user?.email || '';

  const handleLogout = () => {
    clearToken();
    localStorage.removeItem('currentUser');
    toast.success('Signed out successfully.');
    navigate('/login');
  };

  const handleNewQuery = () => {
    resetConversation();
    if (slug) navigate('/welcome');
  };

  /**
   * Show the system's reply and save the exchange together, so a reopened
   * conversation holds the question and its answer as one pair - including a
   * refusal or an error, which are part of the record too.
   */
  const addAiReply = (userMessage, aiMessage) => {
    // A reply produced now types itself in (lib/typing.js); the same
    // conversation reopened later shows at once.
    markFresh(aiMessage);
    setChatHistory((prev) => [...prev, aiMessage]);
    saveExchange(userMessage.text, [userMessage, aiMessage]);
  };

  const handleSendQuery = async (queryText) => {
    if (!queryText.trim()) return;
    // Filters chosen in the query box belong to this one search. They do not
    // change what is searched: the search runs plain, and they travel with
    // the result, which opens already filtered and can be changed or reset.
    const chosenFilters = composerFilters;

    // Add user message
    const userMessage = { sender: 'user', text: queryText };
    setChatHistory((prev) => [...prev, userMessage]);

    if (queryText.length > MAX_QUERY_CHARS) {
      addAiReply(userMessage, {
        sender: 'ai',
        text: `Your description is ${queryText.length} characters long; please shorten it to ${MAX_QUERY_CHARS} or fewer. The facts, what each side claims and what the courts decided are what matter most.`,
      });
      return;
    }

    abortSearch('reset');
    const controller = new AbortController();
    searchAbortRef.current = controller;
    setIsSearching(true);
    setComposerFilters(EMPTY_FILTERS);

    try {
      const res = await retryWhileRestarting(
        () =>
          apiFetch('/query/search', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
            },
            signal: controller.signal,
            body: JSON.stringify({
              query: queryText,
              top_k_judgments: PAGE_SIZE,
              top_k_sections: 3,
              mode: 'answer',
            }),
          }),
        undefined,
        { signal: controller.signal }
      );
      if (controller.signal.aborted) {
        throw new DOMException('Aborted', 'AbortError');
      }

      if (!res.ok) {
        const detail = await errorDetail(res);
        console.error('Search API returned status', res.status, detail);
        // 429 is a rate limit (per user, or the shared service) and 503 a full
        // search queue (backend/app/api/search_slots.py): say "busy",
        // with the server's own explanation when it gave one.
        // 403 with a message is the plan's daily search limit.
        const limitReached = res.status === 403 && Boolean(detail);
        const text =
          (res.status === 429 || res.status === 503)
            ? detail || 'The service is busy right now. Please try again in a minute.'
            : limitReached
              ? detail
              : res.status === 401
                ? 'Your session has expired. Please sign in again.'
                : `The search service returned an error (${res.status}). Please try again.`;
        toast.error(text);
        if (limitReached) refreshPlan();
        addAiReply(userMessage, { sender: 'ai', text, limitReached });
        return;
      }

      const data = await res.json();
      if (controller.signal.aborted) {
        throw new DOMException('Aborted', 'AbortError');
      }
      const citations = data.judgments || [];
      // Each search reports the plan it ran under, so the result's tools
      // lock or unlock to match without a separate request.
      setPlanFromServer(data.plan, data.features);

      // The backend decides whether anything in the archive answers the
      // query. When it says nothing does, that verdict is shown as-is: no
      // judgments, no downloads, no answer. Presenting an unrelated case with
      // a relevance score attached is what this replaced.
      if (data.no_results || citations.length === 0) {
        addAiReply(userMessage, {
          sender: 'ai',
          noResults: true,
          text:
            data.message ||
            'No relevant case is available in our data centre for this query.',
        });
        return;
      }

      // Each result renders its own state (ready / on demand / busy / error)
      // inside the panel. Only when every result failed outright is that worth
      // a sentence up front.
      const allFailed = citations.every((c) => answerStatusOf(c) === ANSWER_STATUS.ERROR);

      addAiReply(userMessage, {
        sender: 'ai',
        citations,
        // The query as typed: "Analyse this case" and retries send it back
        // to POST /query/answer for that result. Stored with the message, so
        // those buttons still work in a conversation reopened days later.
        query: queryText,
        // More relevant judgments exist beyond this page: ResultsPanel offers
        // "More relevant cases", which fetches them with this query.
        hasMore: Boolean(data.has_more),
        ...(activeFilterCount(chosenFilters) > 0 ? { filters: chosenFilters } : {}),
        latencyMs: data.latency_ms,
        // Set when a broad query was answered with a category browse.
        notice: data.notice || '',
        text: allFailed
          ? 'I found matching judgments but could not draft an analysis from them. The authorities are listed below.'
          : '',
      });
    } catch (error) {
      if (error?.name === 'AbortError' || controller.signal.aborted) {
        if (controller.signal.reason !== 'reset') {
          addAiReply(userMessage, { sender: 'ai', text: 'Search stopped.' });
        }
        return;
      }
      console.error('Query pipeline error:', error);
      const errorText = `Unable to reach the backend search service. Make sure the FastAPI server is running.`;
      toast.error('Unable to reach the search service. Please try again in a moment.');
      addAiReply(userMessage, { sender: 'ai', text: errorText });
    } finally {
      if (searchAbortRef.current === controller) {
        searchAbortRef.current = null;
      }
      setIsSearching(false);
    }
  };

  const renderContent = () => {
    // Only Settings and Support remain beside the research screen itself; the
    // old Statutes / Drafts / Saved tabs all opened this same placeholder, and
    // Case History is now the sidebar list.
    if (activeTab !== 'case') {
      const tabTitles = {
        settings: 'Verdict AI Workgroup Settings',
        support: 'Technical Support & Helpdesk',
      };

      return (
        <div className="flex-grow flex flex-col items-center justify-center p-12 text-center animate-[fadeIn_0.4s_ease-out]">
          <span className="material-symbols-outlined text-brand-500 text-6xl mb-4 select-none">
            {activeTab === 'settings' ? 'settings' : 'help_outline'}
          </span>
          <h2 className="font-display text-3xl text-ash-900 mb-2">
            {tabTitles[activeTab] || 'Workspace Section'}
          </h2>
          <p className="text-ash-600 max-w-md text-sm font-prose leading-relaxed">
            This module is being structured for high-stakes integration. Your research and saved
            conversations remain available on the research screen.
          </p>
          <button
            onClick={() => setActiveTab('case')}
            className="mt-6 grad-btn rounded-full px-7 py-3 font-ui text-[13px] font-bold text-white shadow-glow transition-all duration-300 hover:-translate-y-0.5 hover:shadow-glow-lg"
          >
            Return to Research
          </button>
        </div>
      );
    }

    if (chatHistory.length === 0) {
      return <EmptyState />;
    }

    return (
      <div className="flex-grow w-full max-w-4xl mx-auto px-4 sm:px-8 pt-20 sm:pt-24 pb-44 overflow-y-auto">
        <div className="flex flex-col gap-6">
          {chatHistory.map((message, index) => (
            <div
              key={index}
              className={`flex ${message.sender === 'user' ? 'justify-end' : 'justify-start'} animate-[fadeIn_0.3s_ease-out]`}
            >
              {message.sender === 'user' ? (
                // The copy button sits under the bubble and appears on hover,
                // so a long description can be lifted out and sent on.
                <div className="group flex max-w-[88%] sm:max-w-[75%] flex-col items-end">
                  <div className="rounded-2xl rounded-tr-md border border-brand-100 bg-brand-50 px-6 py-4 text-ash-900">
                    <p className="font-prose text-sm leading-relaxed whitespace-pre-wrap">{message.text}</p>
                  </div>
                  <div className="mt-1 opacity-0 transition-opacity group-hover:opacity-100 focus-within:opacity-100">
                    <CopyButton text={message.text} title="Copy your question" compact />
                  </div>
                </div>
              ) : (
                <div className="min-w-0 max-w-full sm:max-w-[85%] flex gap-2 sm:gap-4">
                  <span className="material-symbols-outlined text-brand-500 text-2xl mt-1 select-none flex-shrink-0">
                    gavel
                  </span>
                  <div className="flex flex-col gap-2">
                    <span className="font-display text-base font-semibold text-ash-900">Verdict AI</span>
                    <div className="font-prose text-sm text-ash-900 leading-relaxed">
                      <ResultsPanel message={message} />
                    </div>
                  </div>
                </div>
              )}
            </div>
          ))}

          {isSearching && <RetrievalLoadingState />}
          <div ref={chatEndRef} />
        </div>
      </div>
    );
  };

  return (
    <div className="flex min-h-screen w-full bg-white text-ash-900">
      {/* Sidebar Navigation */}
      <Sidebar
        activeTab={activeTab}
        setActiveTab={setActiveTab}
        onNewQuery={() => {
          closeDrawer();
          handleNewQuery();
        }}
        userEmail={userEmail}
        sessions={sessions}
        activeSessionId={sessionId}
        onOpenSession={(id) => {
          closeDrawer();
          goToSession(id);
        }}
        onPinSession={pinSession}
        onRenameSession={renameSessionTitle}
        onDeleteSession={removeSession}
        loading={historyLoading}
        isOpen={sidebarOpen}
        mobile={isMobile}
        onToggleSidebar={toggleSidebar}
        onLogout={handleLogout}
      />

      {/* Main Workspace Area */}
      <main
        className={`flex-1 flex flex-col min-h-screen relative overflow-hidden transition-[margin] duration-300 ease-in-out ${
          isMobile ? 'ml-0' : sidebarOpen ? 'ml-72' : 'ml-[68px]'
        }`}
      >
        {/* Top AppBar */}
        <TopBar
          sidebarOpen={sidebarOpen}
          onToggleSidebar={toggleSidebar}
        />

        {/* Dynamic Content Frame */}
        {renderContent()}

        {/* Floating Input Area (only on Current Case chat tab) */}
        {activeTab === 'case' && (
          <ChatInput
            onSend={handleSendQuery}
            onStop={handleStopQuery}
            filters={composerFilters}
            onFiltersChange={setComposerFilters}
            loading={isSearching}
            sidebarOpen={sidebarOpen}
            mobile={isMobile}
          />
        )}
      </main>

      {/* Ambient Decorative Blurs */}
      <div className="fixed top-20 right-20 w-96 h-96 bg-brand-50 rounded-full blur-[120px] pointer-events-none -z-10"></div>
      <div className="fixed -bottom-20 -left-20 w-[500px] h-[500px] bg-ash-50 rounded-full blur-[160px] pointer-events-none -z-10"></div>
    </div>
  );
};

export default WelcomeContent;
