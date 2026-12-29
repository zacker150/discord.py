import sys,re
root=sys.argv[1]
p=root+'/discord/state.py'; s=open(p,encoding='utf-8').read()
def r(a,b,n=1):
    global s
    assert s.count(a)==n,(s.count(a),a); s=s.replace(a,b)
# --- ChunkRequest
r('''        self.waiters: List[asyncio.Future[List[Member]]] = []

    def add_members''','''        self.waiters: List[asyncio.Future[List[Member]]] = []
        self.ended: bool = False
        self.error: Optional[Exception] = None
        self.sending: Optional[asyncio.Task[None]] = None
        self.timer: Optional[asyncio.TimerHandle] = None

    def add_members''')
i=s.index("    async def wait(self) -> List[Member]:"); j=s.index("_log = logging.getLogger")
s=s[:i]+'''    async def wait(self) -> List[Member]:
        future = self.get_future()
        try:
            return await future
        finally:
            if future in self.waiters:
                self.waiters.remove(future)

    def get_future(self) -> asyncio.Future[List[Member]]:
        future = self.loop.create_future()
        if self.ended:
            self._resolve(future)
        else:
            self.waiters.append(future)
        return future

    def _resolve(self, future: asyncio.Future[List[Member]]) -> None:
        if future.done():
            return
        if self.error is None:
            future.set_result(self.buffer)
        else:
            future.set_exception(self.error)
            future.exception()  # A waiter that gave up shouldn't cause a "never retrieved" warning.

    def done(self, error: Optional[Exception] = None) -> None:
        self.ended = True
        self.error = error
        if self.timer is not None:
            self.timer.cancel()
        if self.sending is not None:
            self.sending.cancel()
        for future in self.waiters:
            self._resolve(future)
        self.waiters.clear()


'''+s[j:]
# --- end requests of a guild
r('''    def call_handlers(self, key''','''    def _end_chunk_request(self, request: ChunkRequest, error: Optional[Exception] = None) -> None:
        for key, value in list(self._chunk_requests.items()):
            if value is request:
                del self._chunk_requests[key]
        request.done(error)

    def _restart_chunk_timer(self, request: ChunkRequest) -> None:
        if request.timer is not None:
            request.timer.cancel()
        request.timer = self.loop.call_later(30.0, self._end_chunk_request, request, asyncio.TimeoutError())

    async def _send_chunk_request(self, request: ChunkRequest) -> None:
        try:
            await self.chunker(request.guild_id, nonce=request.nonce)
        except Exception as exc:
            self._end_chunk_request(request, exc)
        else:
            if not request.ended:
                self._restart_chunk_timer(request)

    def _stop(self) -> None:
        if self._ready_task is not None:
            self._ready_task.cancel()
        self.clear_chunk_requests(None)

    def _announce_guild(self, guild: Guild, unavailable: Optional[bool]) -> None:
        current = self._get_guild(guild.id)
        if unavailable is False:
            if current is guild and not guild.unavailable:
                self.dispatch('guild_available', guild)
        elif current is not None:
            self.dispatch('guild_join', guild)

    def call_handlers(self, key''')
r('''                request.add_members(members)
                if complete:''','''                request.add_members(members)
                if request.timer is not None:
                    self._restart_chunk_timer(request)
                if complete:''')
# --- query_members
r('''            _log.warning('Timed out waiting for chunks with query %r and limit %d for guild_id %d', query, limit, guild_id)
            raise
''','''            _log.warning('Timed out waiting for chunks with query %r and limit %d for guild_id %d', query, limit, guild_id)
            raise
        finally:
            self._chunk_requests.pop(request.nonce, None)
''')
# --- chunk_guild
i=s.index("        cache = cache or self.member_cache_flags.joined\n"); j=s.index("    def _chunk_timeout")
s=s[:i]+'''        cache = cache or self.member_cache_flags.joined
        if self.is_guild_evicted(guild):
            if wait:
                return []
            future = self.loop.create_future()
            future.set_result([])
            return future

        request = self._chunk_requests.get(guild.id)
        started = request is None
        if request is None:
            self._chunk_requests[guild.id] = request = ChunkRequest(
                guild.id, guild.shard_id, self.loop, self._get_guild, cache=cache
            )
            request.sending = asyncio.create_task(self._send_chunk_request(request))
        elif cache and not request.cache:
            request.cache = True
            request.add_members([request.buffer.pop(0) for _ in range(len(request.buffer))])

        if wait:
            return await request.wait()
        future = request.get_future()
        if started:
            await asyncio.wait([request.sending, future], return_when=asyncio.FIRST_COMPLETED)
        return future

'''+s[j:]
r('''        except asyncio.TimeoutError:
            _log.warning('Somehow timed out waiting for chunks for guild ID %s.', guild.id)

        if unavailable is False:
            self.dispatch('guild_available', guild)
        else:
            self.dispatch('guild_join', guild)
''','''        except asyncio.TimeoutError:
            _log.warning('Somehow timed out waiting for chunks for guild ID %s.', guild.id)
        except Exception:
            _log.exception('Could not request the members of guild ID %s.', guild.id)

        self._announce_guild(guild, unavailable)
''')
r("self._add_ready_state(guild):","self._add_ready_state(guild, unavailable):")
r("def _add_ready_state(self, guild: Guild) -> bool:","def _add_ready_state(self, guild: Guild, unavailable: Optional[bool]) -> bool:",2)
r("put_nowait(guild)","put_nowait((guild, unavailable))",2)
r("        self._remove_guild(guild)\n        self.dispatch('guild_remove', guild)","""        self._remove_guild(guild)
        for request in list(self._chunk_requests.values()):
            if request.guild_id == guild.id:
                self._end_chunk_request(request)
        self.dispatch('guild_remove', guild)""")
# --- ready tasks
for get in ("self._ready_state","self._ready_states[shard_id]"):
    r(f'''                    guild = await asyncio.wait_for({get}.get(), timeout=self.guild_ready_timeout)
                except asyncio.TimeoutError:
                    break
''',f'''                    guild, unavailable = await asyncio.wait_for({get}.get(), timeout=self.guild_ready_timeout)
                except asyncio.TimeoutError:
                    # The timer can win against a guild that arrived at the same moment.
                    if {get}.empty():
                        del {get}
                        break
                    guild, unavailable = {get}.get_nowait()
''')
s=s.replace('''                else:
                    if self._guild_needs_chunking(guild):
                        future = await self.chunk_guild(guild, wait=False)
                        states.append((guild, future))
                    else:
                        if guild.unavailable is False:
                            self.dispatch('guild_available', guild)
                        else:
                            self.dispatch('guild_join', guild)

            for guild, future in states:''','''
                if self._guild_needs_chunking(guild):
                    future = await self.chunk_guild(guild, wait=False)
                    states.append((guild, unavailable, future))
                else:
                    self._announce_guild(guild, unavailable)

            for guild, unavailable, future in states:''')
s=s.replace('''waiting for chunks for guild_id %s.', guild.shard_id, guild.id)

                if guild.unavailable is False:
                    self.dispatch('guild_available', guild)
                else:
                    self.dispatch('guild_join', guild)
''','''waiting for chunks for guild_id %s.', guild.shard_id, guild.id)
                except Exception:
                    _log.exception('Could not request the members of guild ID %s.', guild.id)

                self._announce_guild(guild, unavailable)
''')
r('''            # remove the state
            try:
                del self._ready_state
            except AttributeError:
                pass  # already been deleted somehow

''','')
r('''            # remove the state
            try:
                del self._ready_states[shard_id]
            except KeyError:
                pass  # already been deleted somehow

''','')
r('''        finally:
            self._ready_task = None
''','''        finally:
            if self._ready_task is asyncio.current_task():
                self._ready_task = None
''')
r("await asyncio.gather(*self._ready_tasks.values())","await asyncio.wait(self._ready_tasks.values())")
r('''            self._ready_tasks[shard_id].cancel()
            self.clear_chunk_requests(shard_id)
''','''            self._ready_tasks[shard_id].cancel()
        self.clear_chunk_requests(shard_id)
''')
r('''        for guild_data in data['guilds']:
            self._add_guild_from_data(guild_data)  # type: ignore # _add''','''        for guild in list(self._guilds.values()):
            if guild.shard_id == shard_id:
                self._remove_guild(guild)
        for guild_data in data['guilds']:
            self._add_guild_from_data(guild_data)  # type: ignore # _add''')
r('''    def parse_resumed(self, data: gw.ResumedEvent) -> None:
        self.dispatch('resumed')
        self.dispatch(''','''    def _stop(self) -> None:
        super()._stop()
        for task in self._ready_tasks.values():
            task.cancel()

    def parse_resumed(self, data: gw.ResumedEvent) -> None:
        self.dispatch('resumed')
        self.dispatch(''')
open(p,'w',encoding='utf-8').write(s)
p=root+'/discord/client.py'; s=open(p,encoding='utf-8').read()
r('''            await self.http.close()

            if self._ready''','''            await self.http.close()
            self._connection._stop()

            if self._ready''')
open(p,'w',encoding='utf-8').write(s)
p=root+'/discord/shard.py'; s=open(p,encoding='utf-8').read()
r('''            await self.http.close()
''','''            await self.http.close()
            self._connection._stop()
            if self._ready is not MISSING:
                self._ready.clear()
''')
open(p,'w',encoding='utf-8').write(s)
