;; Generate the synchronous and asynchronous walkers from one traversal.
(defmacro define-tree-walker [name [mode None]]
  (setv asynchronous (= mode :async)
        modifiers (if asynchronous [:async] [])
        exit-parameter (if asynchronous '[[on-exit None]] [])
        exit-argument (if asynchronous '[on-exit] [])
        exit-body (if asynchronous
                    '[(when (is-not on-exit None) (await (on-exit node)))]
                    []))

  (defn call [expression]
    (if asynchronous `(await ~expression) expression))

  (defn visit [child]
    (call `(~name ~child transform ~@exit-argument)))

  (defn visit-items [items]
    `(lfor child ~items
       (if (isinstance child #(dict list))
         ~(visit 'child)
         child)))

  `(defn ~@modifiers ~name [node transform ~@exit-parameter]
     (setv node ~(call '(transform node)))
     (cond
       (isinstance node dict)
       (for [[key value] (.items node)]
         (cond
           ;; Treat a dict-held list as a container of children, rather than a node.
           (isinstance value list) (setv (get node key) ~(visit-items 'value))
           (isinstance value dict) (setv (get node key) ~(visit 'value))))
       (isinstance node list)
       (setv node ~(visit-items 'node)))
     ~@exit-body
     node))

(define-tree-walker map-tree)
(define-tree-walker map-tree-async :async)
